package contract

import (
	"fmt"
	"slices"
)

// Local workers consume a separate queue per runtime to avoid delivery to an
// incompatible process. Remote images ship only the ONNX dependencies.
var LocalQueues = []string{
	"gpu.small", "cpu.local",
	"cpu.local.sklearn", "cpu.local.xgboost",
	"cpu.local.pytorch", "gpu.small.pytorch",
	"cpu.local.transformers", "gpu.small.transformers",
	"cpu.local.llamacpp",
}

func Queue(tier, framework string) string {
	if framework == "" || framework == "onnx" {
		return tier
	}
	return tier + "." + framework
}

func Check(framework, tier string, files map[string]bool, schema *Schema, width int) error {
	if schema != nil {
		if err := schema.Validate(framework, width); err != nil {
			return err
		}
	}
	if framework == "onnx" {
		if !files["model.onnx"] {
			return fmt.Errorf("model.onnx required")
		}
		return nil
	}
	if !slices.Contains(LocalQueues, Queue(tier, framework)) {
		return fmt.Errorf("unsupported framework and hardware tier")
	}
	required := map[string][]string{
		"sklearn": {"model.skops"}, "xgboost": {"model.ubj"}, "pytorch": {"model.safetensors", "config.json"},
		"llamacpp": {"model.gguf"}, "transformers": {"model.safetensors", "config.json"},
	}[framework]
	if required == nil {
		return fmt.Errorf("unknown framework")
	}
	if framework == "transformers" || framework == "llamacpp" {
		if schema == nil {
			return fmt.Errorf("input_schema required")
		}
		if framework == "transformers" {
			if schema.Fields[0].Type == "text" {
				required = append(required, "tokenizer.json")
			} else {
				required = append(required, "preprocessor_config.json")
			}
		}
	}
	for _, f := range required {
		if !files[f] {
			return fmt.Errorf("%s required", f)
		}
	}
	if len(files) != len(required) {
		return fmt.Errorf("unexpected model files")
	}
	return nil
}
