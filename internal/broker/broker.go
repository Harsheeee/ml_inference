package broker

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"slices"
	"strconv"
	"sync"
	"time"

	amqp "github.com/rabbitmq/amqp091-go"
	"github.com/redis/go-redis/v9"
	"ml-inference/internal/api"
	"ml-inference/internal/contract"
	"ml-inference/internal/registry"
)

const exchange = "inference.exchange"

type Broker struct {
	Cache    *redis.Client
	Store    *registry.Store
	conn     *amqp.Connection
	ch       *amqp.Channel
	mu       sync.Mutex
	closed   bool
	nextDial time.Time
	maxDepth int
	results  *redis.PubSub
	waiters  sync.Map // result channel name -> buffered wake-up signal
}

func Open(cache *redis.Client, store *registry.Store) (*Broker, error) {
	b := &Broker{Cache: cache, Store: store, maxDepth: 1000}
	if err := b.connect(); err != nil {
		return nil, err
	}
	b.results = cache.PSubscribe(context.Background(), "result:*")
	go b.dispatch()
	return b, nil
}
func (b *Broker) Close() {
	if b.results != nil {
		b.results.Close()
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.closed = true
	if b.conn != nil {
		b.conn.Close()
	}
}

// connect runs under mu after startup. Never replay an uncertain publish.
func (b *Broker) connect() error {
	if b.closed {
		return amqp.ErrClosed
	}
	if b.conn != nil && !b.conn.IsClosed() && !b.ch.IsClosed() {
		return nil
	}
	if time.Now().Before(b.nextDial) {
		return amqp.ErrClosed
	}
	b.nextDial = time.Now().Add(time.Second)
	if b.conn != nil {
		b.conn.Close()
	}
	credentials := url.UserPassword(os.Getenv("RABBITMQ_USER"), os.Getenv("RABBITMQ_PASSWORD"))
	addr := os.Getenv("RABBITMQ_ADDR")
	if addr == "" {
		addr = "127.0.0.1:5672"
	}
	conn, err := amqp.DialConfig("amqp://"+credentials.String()+"@"+addr+"/", amqp.Config{Dial: amqp.DefaultDial(4 * time.Second)})
	if err != nil {
		return err
	}
	ch, err := conn.Channel()
	if err != nil {
		conn.Close()
		return err
	}
	b.conn, b.ch = conn, ch
	if err = b.setup(); err != nil {
		conn.Close()
		return err
	}
	b.nextDial = time.Time{}
	return nil
}
func (b *Broker) dispatch() {
	for message := range b.results.Channel() {
		if waiter, ok := b.waiters.Load(message.Channel); ok {
			select {
			case waiter.(chan struct{}) <- struct{}{}:
			default:
			}
		}
	}
}
func (b *Broker) setup() error {
	ch := b.ch
	if err := ch.ExchangeDeclare(exchange, "topic", true, false, false, false, nil); err != nil {
		return err
	}
	if _, err := ch.QueueDeclare("inference.dlq", true, false, false, false, nil); err != nil {
		return err
	}
	for _, tier := range append(slices.Clone(contract.LocalQueues), "gpu.t4", "cpu.remote") {
		_, err := ch.QueueDeclare(tier, true, false, false, false, amqp.Table{"x-dead-letter-exchange": "", "x-dead-letter-routing-key": "inference.dlq", "x-max-priority": int32(3)})
		if err != nil {
			return err
		}
		if err = ch.QueueBind(tier, "infer."+tier, exchange, false, nil); err != nil {
			return err
		}
	}
	return ch.Confirm(false)
}

var allow = redis.NewScript(`
for i,key in ipairs(KEYS) do
  redis.call('ZREMRANGEBYSCORE',key,'-inf',ARGV[1]-60000)
  if redis.call('ZCARD',key) >= tonumber(ARGV[i+2]) then return 0 end
end
for _,key in ipairs(KEYS) do
  redis.call('ZADD',key,ARGV[1],ARGV[2])
  redis.call('EXPIRE',key,60)
end
return 1`)

func WorkerSet(tier string) string {
	if tier == "gpu.t4" {
		return "remote_workers"
	}
	return "remote_workers:" + tier
}

func (b *Broker) RemoteWorkers(ctx context.Context, tier string) ([]string, error) {
	return b.Cache.ZRangeByScore(ctx, WorkerSet(tier), &redis.ZRangeBy{Min: strconv.FormatInt(time.Now().UnixMilli()+1, 10), Max: "+inf"}).Result()
}

func (b *Broker) Submit(ctx context.Context, j api.Job) error {
	p := registry.Current(ctx)
	keys := []string{"rpm:" + p.Key}
	if p.AccountRPM > 0 {
		keys = append(keys, "account-rpm:"+p.User)
	}
	ok, err := allow.Run(ctx, b.Cache, keys, j.Created, j.ID, p.RPM, p.AccountRPM).Int()
	if err != nil {
		return err
	}
	if ok == 0 {
		return api.ErrBusy
	}
	model, err := b.Store.Resolve(ctx, j.Model)
	if err != nil {
		return err
	}
	j.Framework = model.Framework
	if model.Schema != nil {
		if j.Named == nil {
			return fmt.Errorf("%w: expected named inputs", api.ErrInput)
		}
		j.Inputs, j.Payload, err = model.Schema.Bind(j.Named)
		if err != nil {
			return fmt.Errorf("%w: %v", api.ErrInput, err)
		}
		if j.Payload != "" {
			j.InputKind = model.Schema.Fields[0].Type
		}
	} else if j.Named != nil {
		return fmt.Errorf("%w: expected numeric array", api.ErrInput)
	}
	if model.Width != 0 && len(j.Inputs) != model.Width {
		return fmt.Errorf("%w: expected %d features", api.ErrInput, model.Width)
	}
	j.User, j.Tier, j.Version, j.VRAM = p.User, model.Tier, model.Version, model.VRAM
	return b.send(ctx, j, false, false)
}
func (b *Broker) Retry(ctx context.Context, j api.Job, dead bool) error {
	return b.send(ctx, j, true, dead)
}

// Serialize queue inspection and publishing, but let confirmations overlap.
func (b *Broker) send(ctx context.Context, j api.Job, retry, dead bool) error {
	confirm, err := b.enqueue(ctx, j, retry, dead)
	if err != nil {
		return err
	}
	wait, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	ack, err := confirm.WaitContext(wait)
	if err != nil {
		return err
	}
	if !ack {
		return errors.New("publish rejected")
	}
	return nil
}
func (b *Broker) enqueue(ctx context.Context, j api.Job, retry, dead bool) (*amqp.DeferredConfirmation, error) {
	body, err := json.Marshal(j)
	if err != nil {
		return nil, err
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if err := b.connect(); err != nil {
		return nil, err
	}
	queue := contract.Queue(j.Tier, j.Framework)
	if !retry {
		q, err := b.ch.QueueInspect(queue)
		if err != nil {
			return nil, err
		}
		if os.Getenv("REQUIRE_ONLINE_WORKER") == "true" {
			local := slices.Contains(contract.LocalQueues, queue)
			if local && q.Consumers == 0 {
				return nil, api.ErrBusy
			}
			if !local {
				workers, err := b.RemoteWorkers(ctx, j.Tier)
				if err != nil {
					return nil, err
				}
				if len(workers) == 0 {
					return nil, api.ErrBusy
				}
			}
		}
		if q.Messages >= b.maxDepth {
			return nil, api.ErrBusy
		}
		_, err = b.Cache.TxPipelined(ctx, func(p redis.Pipeliner) error {
			p.Set(ctx, "owner:"+j.ID, j.User, 24*time.Hour)
			p.Set(ctx, "job:"+j.ID, `{"status":"queued"}`, 24*time.Hour)
			return nil
		})
		if err != nil {
			return nil, err
		}
	}
	ex, routing := exchange, "infer."+queue
	if dead {
		ex, routing = "", "inference.dlq"
	}
	return b.ch.PublishWithDeferredConfirmWithContext(ctx, ex, routing, false, false, amqp.Publishing{
		ContentType: "application/json", DeliveryMode: amqp.Persistent, MessageId: j.ID, Body: body, Priority: uint8(j.Attempt)})
}
func (b *Broker) Channel() (*amqp.Channel, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if err := b.connect(); err != nil {
		return nil, err
	}
	return b.conn.Channel()
}
func (b *Broker) Lookup(ctx context.Context, id string) (json.RawMessage, error) {
	user, err := b.Cache.Get(ctx, "owner:"+id).Result()
	if err == redis.Nil {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if user != registry.Current(ctx).User {
		return nil, nil
	}
	data, err := b.Cache.Get(ctx, "job:"+id).Bytes()
	if err == redis.Nil {
		return nil, nil
	}
	return data, err
}
func (b *Broker) Wait(ctx context.Context, id string) (json.RawMessage, error) {
	key := "result:" + id
	ready := make(chan struct{}, 1)
	b.waiters.Store(key, ready)
	defer b.waiters.Delete(key)
	// Catch completions before registration and recover if Redis reconnects.
	poll := time.NewTicker(250 * time.Millisecond)
	defer poll.Stop()
	for {
		data, err := b.Cache.Get(ctx, key).Bytes()
		if err != redis.Nil {
			return data, err
		}
		select {
		case <-ctx.Done():
			return nil, ctx.Err()
		case <-ready:
		case <-poll.C:
		}
	}
}
