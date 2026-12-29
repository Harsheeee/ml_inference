package contract

import (
	"bytes"
	"encoding/base64"
	"image"
	"image/jpeg"
	"image/png"
	"slices"
	"strings"
	"testing"
)

func TestImageSchemaAndPayload(t *testing.T) {
	img := image.NewGray(image.Rect(0, 0, 2, 1))
	for _, format := range []string{"png", "jpeg"} {
		t.Run(format, func(t *testing.T) {
			var buf bytes.Buffer
			var err error
			if format == "png" {
				err = png.Encode(&buf, img)
			} else {
				err = jpeg.Encode(&buf, img, nil)
			}
			if err != nil {
				t.Fatal(err)
			}
			encoded := base64.StdEncoding.EncodeToString(buf.Bytes())
			schema := Schema{Fields: []Field{{Name: "photo", Type: "image", Example: encoded, MaxLength: len(encoded)}}}
			files := map[string]bool{"config.json": true, "model.safetensors": true, "preprocessor_config.json": true}
			if err := Check("transformers", "cpu.local", files, &schema, 0); err != nil {
				t.Fatal(err)
			}
			if schema.Validate("llamacpp", 0) == nil {
				t.Fatal("accepted image prompt")
			}
			values, payload, err := schema.Bind(map[string]any{"photo": encoded})
			if err != nil || payload != encoded || len(values) != 0 {
				t.Fatal("image changed", err)
			}
			for _, bad := range []string{"!!!", "AAAA", encoded + "AAAA", "YW\nJj"} {
				if _, _, err := schema.Bind(map[string]any{"photo": bad}); err == nil {
					t.Fatal("accepted invalid image")
				}
			}
		})
	}
}

func TestNamedFeatureBoundaries(t *testing.T) {
	s := Schema{Fields: []Field{
		{Name: "paid", Type: "boolean", Example: false},
		{Name: "plan", Type: "string", Enum: []string{"basic", "plus"}, Example: "plus", Default: "basic"},
		{Name: "weight", Type: "number", Example: 0.5},
	}}
	if err := s.Validate("xgboost", 3); err != nil {
		t.Fatal(err)
	}
	v, _, err := s.Bind(map[string]any{"weight": 0.5, "paid": true})
	if err != nil || !slices.Equal(v, []float32{1, 0, 0.5}) {
		t.Fatal(v, err)
	}
	lo, hi := 2.0, 1.0
	for _, bad := range []Field{
		{Type: "number", Example: 1e100},
		{Type: "integer", Example: float64(16777217)},
		{Type: "number", Example: 1.0, Minimum: &lo, Maximum: &hi},
		{Type: "boolean", Example: false, Minimum: &hi},
		{Type: "boolean", Example: false, MaxLength: 1},
		{Type: "string", Example: "a", Enum: []string{"a", "a"}},
		{Type: "string", Example: "a", Enum: []string{"", "a"}},
		{Type: "string", Example: "a"},
		{Type: "integer", Example: 1.0, Description: strings.Repeat("a", 513)},
	} {
		bad.Name = "feature"
		if (Schema{Fields: []Field{bad}}).Validate("onnx", 0) == nil {
			t.Errorf("accepted %#v", bad)
		}
	}
	for _, n := range []int{0, 129} {
		if (Schema{Fields: make([]Field, n)}).Validate("onnx", 0) == nil {
			t.Errorf("accepted %d fields", n)
		}
	}
}

func TestTextLimitsAndManifest(t *testing.T) {
	s := Schema{Fields: []Field{{Name: "prompt", Type: "text", MaxLength: 2, Example: "東京"}}}
	if err := s.Validate("transformers", 0); err != nil {
		t.Fatal(err)
	}
	if s.Validate("transformers", 1) == nil {
		t.Error("text accepted fixed width")
	}
	for _, size := range []int{0, 60001} {
		s.Fields[0].MaxLength = size
		if s.Validate("transformers", 0) == nil {
			t.Fatal(size)
		}
	}
	for _, files := range []map[string]bool{
		{"model.safetensors": true},
		{"model.safetensors": true, "config.json": true, "custom.py": true},
	} {
		if Check("pytorch", "cpu.local", files, nil, 0) == nil {
			t.Fatal("bad manifest", files)
		}
	}
	if Check("onnx", "cpu.remote", map[string]bool{}, nil, 0) == nil {
		t.Fatal("missing ONNX file")
	}
	if Check("onnx", "cpu.remote", map[string]bool{"model.onnx": true}, nil, 0) != nil {
		t.Fatal("remote ONNX rejected")
	}
	if Check("llamacpp", "cpu.local", map[string]bool{"model.gguf": true}, &s, 0) == nil {
		t.Fatal("invalid text schema accepted")
	}
	if Check("", "cpu.local", map[string]bool{}, nil, 0) == nil {
		t.Fatal("registration must declare a framework")
	}
	if Queue("gpu.small", "") != "gpu.small" {
		t.Fatal("legacy queue changed")
	}
}
