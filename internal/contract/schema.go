// Package contract defines the public input format of one immutable model version.
package contract

import (
	"bytes"
	"encoding/base64"
	"fmt"
	"image"
	_ "image/jpeg"
	_ "image/png"
	"math"
	"regexp"
	"slices"
	"strings"
	"unicode/utf8"
)

type Schema struct {
	Fields []Field `json:"fields"`
}
type Field struct {
	Name        string   `json:"name"`
	Type        string   `json:"type"`
	Description string   `json:"description,omitempty"`
	Minimum     *float64 `json:"minimum,omitempty"`
	Maximum     *float64 `json:"maximum,omitempty"`
	Enum        []string `json:"enum,omitempty"`
	Default     any      `json:"default,omitempty"`
	Example     any      `json:"example,omitempty"`
	MaxLength   int      `json:"max_length,omitempty"`
}

var name = regexp.MustCompile("^[A-Za-z][A-Za-z0-9_]{0,63}$")

func (f Field) encode(value any) (float32, error) {
	switch f.Type {
	case "boolean":
		if b, ok := value.(bool); ok {
			if b {
				return 1, nil
			}
			return 0, nil
		}
	case "string":
		if s, ok := value.(string); ok {
			if i := slices.Index(f.Enum, s); i >= 0 {
				return float32(i), nil
			}
		}
		return 0, fmt.Errorf("inputs.%s must be one of %q", f.Name, f.Enum)
	case "text", "image":
		if s, ok := value.(string); ok && strings.TrimSpace(s) != "" && utf8.RuneCountInString(s) <= f.MaxLength {
			if f.Type == "image" {
				raw, err := base64.StdEncoding.Strict().DecodeString(s)
				if err != nil || strings.ContainsAny(s, "\r\n") {
					return 0, fmt.Errorf("inputs.%s requires base64", f.Name)
				}
				cfg, _, err := image.DecodeConfig(bytes.NewReader(raw))
				if err != nil || cfg.Width < 1 || cfg.Height < 1 || cfg.Width > 4_000_000/cfg.Height {
					return 0, fmt.Errorf("inputs.%s requires a PNG or JPEG up to 4 million pixels", f.Name)
				}
			}
			return 0, nil
		}
		return 0, fmt.Errorf("inputs.%s requires a non-empty %s string up to %d characters", f.Name, f.Type, f.MaxLength)
	case "number", "integer":
		if n, ok := value.(float64); ok && math.Abs(n) <= math.MaxFloat32 && (f.Type != "integer" || float64(float32(n)) == n && math.Trunc(n) == n) {
			if f.Minimum != nil && n < *f.Minimum {
				return 0, fmt.Errorf("inputs.%s must be >= %g", f.Name, *f.Minimum)
			}
			if f.Maximum != nil && n > *f.Maximum {
				return 0, fmt.Errorf("inputs.%s must be <= %g", f.Name, *f.Maximum)
			}
			return float32(n), nil
		}
	}
	return 0, fmt.Errorf("inputs.%s expected %s", f.Name, f.Type)
}

func (s Schema) Validate(framework string, width int) error {
	if len(s.Fields) == 0 || len(s.Fields) > 128 || width != 0 && width != len(s.Fields) {
		return fmt.Errorf("expected 1-128 fields matching input_width")
	}
	seen := map[string]bool{}
	for _, f := range s.Fields {
		if !name.MatchString(f.Name) || seen[f.Name] || len(f.Description) > 512 {
			return fmt.Errorf("invalid or duplicate field %q", f.Name)
		}
		seen[f.Name] = true
		numeric := f.Type == "integer" || f.Type == "number"
		special := f.Type == "text" || f.Type == "image"
		if special != (framework == "transformers" || framework == "llamacpp") || framework == "llamacpp" && f.Type != "text" {
			return fmt.Errorf("invalid field type for %s", framework)
		}
		if special && (len(s.Fields) != 1 || width != 0 || f.MaxLength < 1 || f.MaxLength > 60000) {
			return fmt.Errorf("expected one field with max_length 1-60000 and no input_width")
		}
		if !special && f.MaxLength != 0 {
			return fmt.Errorf("max_length requires text or image")
		}
		if !numeric && (f.Minimum != nil || f.Maximum != nil) || f.Minimum != nil && f.Maximum != nil && *f.Minimum > *f.Maximum {
			return fmt.Errorf("invalid bounds for %s", f.Name)
		}
		if (f.Type == "string") != (len(f.Enum) > 0) || len(f.Enum) > 128 {
			return fmt.Errorf("invalid enum for %s", f.Name)
		}
		for i, v := range f.Enum {
			if v == "" || slices.Contains(f.Enum[:i], v) {
				return fmt.Errorf("empty or duplicate enum value for %s", f.Name)
			}
		}
		if f.Default != nil {
			if _, err := f.encode(f.Default); err != nil {
				return err
			}
		}
		if f.Example == nil {
			return fmt.Errorf("example required for %s", f.Name)
		}
		if _, err := f.encode(f.Example); err != nil {
			return err
		}
	}
	return nil
}

// Bind maps named features to their training order. Only the normalized payload
// crosses the broker boundary.
func (s Schema) Bind(input map[string]any) ([]float32, string, error) {
	values := make([]float32, 0, len(s.Fields))
	count := 0
	var payload string
	for _, f := range s.Fields {
		value, ok := input[f.Name]
		if !ok {
			value = f.Default
			if value == nil {
				return nil, "", fmt.Errorf("inputs.%s is required", f.Name)
			}
		} else {
			count++
		}
		n, err := f.encode(value)
		if err != nil {
			return nil, "", err
		}
		if f.Type == "text" || f.Type == "image" {
			payload = value.(string)
		} else {
			values = append(values, n)
		}
	}
	if count != len(input) {
		for key := range input {
			if !slices.ContainsFunc(s.Fields, func(f Field) bool { return f.Name == key }) {
				return nil, "", fmt.Errorf("unknown field inputs.%s", key)
			}
		}
	}
	return values, payload, nil
}
