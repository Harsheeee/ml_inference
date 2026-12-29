package contract

import (
	"encoding/json"
	"slices"
	"testing"
)

func TestSchema(t *testing.T) {
	var s Schema
	if err := json.Unmarshal([]byte(`{"fields":[{"name":"size","type":"integer","minimum":1,"maximum":4,"example":3},{"name":"color","type":"string","enum":["red","green"],"example":"green"},{"name":"member","type":"boolean","default":false,"example":true}]}`), &s); err != nil {
		t.Fatal(err)
	}
	if err := s.Validate("onnx", 3); err != nil {
		t.Fatal(err)
	}
	got, _, err := s.Bind(map[string]any{"color": "green", "size": float64(4)})
	if err != nil || !slices.Equal(got, []float32{4, 1, 0}) {
		t.Fatal(got, err)
	}
	for _, bad := range []string{`{}`, `{"size":1.5,"color":"red"}`, `{"size":1,"color":"blue"}`, `{"size":0,"color":"red"}`, `{"size":5,"color":"red"}`, `{"size":1,"color":"red","member":null}`, `{"size":1,"color":"red","extra":0}`} {
		var input map[string]any
		if json.Unmarshal([]byte(bad), &input) != nil {
			t.Fatal(bad)
		}
		if _, _, err := s.Bind(input); err == nil {
			t.Fatal(bad)
		}
	}
	for _, change := range []func(*Field){
		func(f *Field) { f.Name = "color" }, func(f *Field) { f.Type = "object" }, func(f *Field) { f.Example = nil }, func(f *Field) { f.Default = 12.0 }, func(f *Field) { f.Name = "bad.name" },
	} {
		invalid := Schema{Fields: slices.Clone(s.Fields)}
		change(&invalid.Fields[0])
		if invalid.Validate("onnx", 3) == nil {
			t.Fatal(invalid)
		}
	}
	if s.Validate("onnx", 1) == nil || s.Validate("transformers", 0) == nil {
		t.Fatal("wrong shape")
	}
}
func TestRuntimes(t *testing.T) {
	text := &Schema{Fields: []Field{{Name: "prompt", Type: "text", MaxLength: 5, Example: "hello"}}}
	for _, tc := range []struct {
		runtime, tier string
		files         []string
		schema        *Schema
		ok            bool
	}{
		{"pytorch", "gpu.small", []string{"model.safetensors", "config.json"}, nil, true},
		{"sklearn", "cpu.local", []string{"model.skops"}, nil, true},
		{"xgboost", "cpu.remote", []string{"model.ubj"}, nil, false},
		{"sklearn", "cpu.local", []string{"model.pkl"}, nil, false},
		{"transformers", "cpu.local", []string{"model.safetensors", "config.json", "tokenizer.json"}, text, true},
		{"llamacpp", "cpu.local", []string{"model.gguf"}, text, true},
		{"llamacpp", "cpu.local", []string{"model.gguf"}, nil, false},
	} {
		files := map[string]bool{}
		for _, f := range tc.files {
			files[f] = true
		}
		err := Check(tc.runtime, tc.tier, files, tc.schema, 0)
		if (err == nil) != tc.ok || tc.ok && !slices.Contains(LocalQueues, Queue(tc.tier, tc.runtime)) {
			t.Fatal(tc, err)
		}
	}
	for _, value := range []any{"", "abcdef", false} {
		if _, _, err := text.Bind(map[string]any{"prompt": value}); err == nil {
			t.Fatal(value)
		}
	}
}
