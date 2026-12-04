package hme

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/tidwall/gjson"
)

func TestMailDomainRequestsUseJSONHeaders(t *testing.T) {
	contentType, acceptType := requestTypes("p68-maildomainws.icloud.com")

	if contentType != "application/json" {
		t.Fatalf("expected application/json content type, got %q", contentType)
	}
	if acceptType != "application/json" {
		t.Fatalf("expected application/json accept type, got %q", acceptType)
	}
}

func TestGeneratePayloadIsEmptyObject(t *testing.T) {
	raw, err := json.Marshal(generatePayload())
	if err != nil {
		t.Fatal(err)
	}

	if string(raw) != "{}" {
		t.Fatalf("expected empty JSON object payload, got %s", raw)
	}
}

func TestAPIErrorDetailPreservesStructuredErrorFields(t *testing.T) {
	parsed := gjson.Parse(`{
		"success": false,
		"error": {
			"errorMessage": "Error Description not available",
			"errorCode": "THROTTLED",
			"errorDescription": "account creation is temporarily blocked",
			"requestInfo": [{"country": "DE"}]
		},
		"trustTokens": ["must-not-leak"]
	}`)

	detail := apiErrorDetail(parsed)
	parsedDetail := gjson.Parse(detail)
	for path, want := range map[string]string{
		"errorCode":                      "THROTTLED",
		"errorDescription":               "account creation is temporarily blocked",
		"requestInfo.0.country":          "DE",
	} {
		if got := parsedDetail.Get(path).String(); got != want {
			t.Fatalf("error detail %q path %s = %q, want %q", detail, path, got, want)
		}
	}
	if strings.Contains(detail, "must-not-leak") {
		t.Fatalf("error detail leaked fields outside the error object: %q", detail)
	}
}

func TestAPIErrorDetailFallsBackToErrorMessage(t *testing.T) {
	parsed := gjson.Parse(`{"error":{"errorMessage":"plain failure"}}`)
	if got := apiErrorDetail(parsed); got != `{"errorMessage":"plain failure"}` {
		t.Fatalf("unexpected detail: %q", got)
	}
}
