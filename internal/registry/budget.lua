-- Reserve both classes atomically. Keep headroom for older and untracked calls.
local a,b,limitA,limitB = tonumber(ARGV[1]),tonumber(ARGV[2]),tonumber(ARGV[3]),tonumber(ARGV[4])
if not limitA or not limitB or limitA<0 or limitB<0 or limitA>190000 or limitB>1900000 or a<0 or b<0 then
    return redis.error_reply('invalid R2 budget')
end
local used = redis.call('HMGET', KEYS[1], 'A', 'B')
if tonumber(used[1] or 0)+a>limitA or tonumber(used[2] or 0)+b>limitB then return 0 end
redis.call('HINCRBY',KEYS[1],'A',a)
redis.call('HINCRBY',KEYS[1],'B',b)
redis.call('EXPIRE',KEYS[1], 5356800)
return 1
