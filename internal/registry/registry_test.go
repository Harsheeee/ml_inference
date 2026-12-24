package registry

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRejectInvalidUploads(t *testing.T) {
	for _, body := range []string{
		`{"slug":"user/a","input_width":4097,"framework":"onnx","hardware_tier":"gpu.small","filenames":["model.onnx"]}`,
		`{"slug":"demo/mean","framework":"onnx","hardware_tier":"gpu.small","filenames":["model.onnx"]}`,
		`{"slug":"user/a","framework":"onnx","hardware_tier":"gpu.small","filenames":["model.onnx","../file"]}`,
		`{"slug":"user/a","framework":"onnx","hardware_tier":"gpu.small","filenames":["model.onnx","model.onnx"]}`,
		`{"slug":"user/a","framework":"onnx","hardware_tier":"gpu.t4","filenames":[]}`,
	} {
		w := httptest.NewRecorder()
		new(Store).Create(w, httptest.NewRequest("POST", "/v1/models", strings.NewReader(body)))
		if w.Code != 400 {
			t.Error(body)
		}
	}
}

func TestR2OffByDefault(t *testing.T) {
	s := new(Store)
	for _, handler := range []http.HandlerFunc{s.Create, s.Finalize, s.Download} {
		w := httptest.NewRecorder()
		handler(w, httptest.NewRequest("POST", "/", strings.NewReader(`{"slug":"user/a","framework":"onnx","hardware_tier":"gpu.small","filenames":["model.onnx"]}`)))
		if w.Code != 503 {
			t.Errorf("expected disabled, got %d", w.Code)
		}
	}
}
