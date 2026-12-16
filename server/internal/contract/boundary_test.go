package contract

import (
	"encoding/json"
	"net/url"
	"reflect"
	"testing"
)

func TestNativeJSONBoundary(t *testing.T) {
	value, keys, err := Decode([]byte(`{"goal":"old","number":9007199254740993,"goal":"new"}`))
	if err != nil {
		t.Fatal(err)
	}
	object, ok := value.(map[string]any)
	if !ok || object["goal"] != "new" || object["number"] != json.Number("9007199254740993") ||
		!reflect.DeepEqual(keys, []string{"goal", "number"}) {
		t.Fatal(value, keys)
	}
	for _, invalid := range []string{"", `{"goal":}`, `{} {}`, `{} null`, `{"value":NaN}`, `{"value":Infinity}`, "\xef\xbb\xbf{}"} {
		if _, _, err := Decode([]byte(invalid)); err == nil {
			t.Errorf("accepted invalid JSON: %q", invalid)
		}
	}
	// encoding/json's replacement behavior must not revive the old surrogate
	// sentinel, which used to turn validation input into an HTTP 500.
	value, _, err = Decode([]byte(`{"goal":"\ud800"}`))
	if err != nil || value.(map[string]any)["goal"] != "\ufffd" {
		t.Fatal(value, err)
	}
}

func TestNativeIntegerParameters(t *testing.T) {
	for _, invalid := range []string{"1_0", "10.0", " 10 ", "1e1", "9223372036854775808", "0", "101"} {
		if _, issues := ValidateLimit(url.Values{"limit": {invalid}}, 25); len(issues) != 1 ||
			!reflect.DeepEqual(issues[0].Loc, []any{"query", "limit"}) {
			t.Errorf("accepted invalid limit %q: %v", invalid, issues)
		}
	}
	if limit, issues := ValidateLimit(url.Values{"limit": {"1", "100"}}, 25); limit != 100 || len(issues) != 0 {
		t.Fatal(limit, issues)
	}
	if limit, issues := ValidateLimit(nil, 25); limit != 25 || len(issues) != 0 {
		t.Fatal(limit, issues)
	}
}

func TestCaptainHeartbeatListIssueOrder(t *testing.T) {
	focus := make([]any, 101)
	for i := range focus {
		focus[i] = "item"
	}
	aliases := make([]any, 11)
	for i := range aliases {
		aliases[i] = "other"
	}
	aliases[0], aliases[10] = " session ", false
	body := map[string]any{
		"wake_count": json.Number("0"), "state": "active", "focus": focus,
		"sessions": []any{map[string]any{"id": "session", "name": "Session", "aliases": aliases}, false},
		"pickup":   map[string]any{"charter_repositories": "not a list"},
	}
	_, issues := ValidateCaptainHeartbeat(body, nil)
	want := []Issue{
		{[]any{"body", "charter_revision"}, "Field required"},
		{[]any{"body", "focus"}, "List should have at most 100 items after validation, not 101"},
		{[]any{"body", "sessions", 0, "aliases", 0}, "Alias should differ from the session id"},
		{[]any{"body", "sessions", 0, "aliases", 10}, "Input should be a valid string"},
		{[]any{"body", "sessions", 1}, "Input should be a valid object"},
		{[]any{"body", "pickup", "charter_repositories"}, "Input should be a valid list"},
	}
	if !reflect.DeepEqual(issues, want) {
		t.Fatalf("issues = %v, want %v", issues, want)
	}
}

func TestStrictIntegerRetainsPrecisionAndMinimumIssues(t *testing.T) {
	for _, test := range []struct {
		input   any
		minimum int64
		want    json.Number
		message string
	}{
		{json.Number("-0"), 0, "0", ""},
		{json.Number("9007199254740993"), 1, "9007199254740993", ""},
		{json.Number("9223372036854775808"), 1, "9223372036854775808", ""},
		{json.Number("-9223372036854775809"), 0, "-9223372036854775809", "Input should be greater than or equal to 0"},
		{json.Number("0"), 1, "0", "Input should be greater than or equal to 1"},
		{json.Number("1.0"), 0, "0", "Input should be a valid integer"},
		{json.Number("1e2"), 0, "0", "Input should be a valid integer"},
		{"1", 0, "0", "Input should be a valid integer"},
		{true, 0, "0", "Input should be a valid integer"},
	} {
		v := validator{}
		loc := []any{"body", "expected_revision"}
		got := v.strictInteger(test.input, loc, test.minimum)
		if got != test.want {
			t.Fatalf("%v: got %q, want %q", test.input, got, test.want)
		}
		var want []Issue
		if test.message != "" {
			want = []Issue{{Loc: loc, Msg: test.message}}
		}
		if !reflect.DeepEqual(v.issues, want) {
			t.Fatalf("%v: issues = %v, want %v", test.input, v.issues, want)
		}
	}
}

func TestRFC3339TimestampsAndReceiptSpelling(t *testing.T) {
	for _, test := range []struct{ input, expected string }{
		{"2026-11-27T12:34:56Z", `"2026-11-27T12:34:56Z"`},
		{"2026-11-27T12:34:56.1234567+01:30", `"2026-11-27T12:34:56.123456+01:30"`},
		{"2026-11-27T12:34:56.1+00:00", `"2026-11-27T12:34:56.100000Z"`},
	} {
		value, issues := ValidateTimestamp(test.input, []any{"body", "observed_at"})
		if len(issues) != 0 {
			t.Fatal(issues)
		}
		actual, err := Canonical(value)
		if err != nil || actual != test.expected {
			t.Fatal(actual, test.expected, err)
		}
	}
	for _, invalid := range []any{nil, true, json.Number("1700000000"), "1700000000", "2026-11-27",
		"2026-11-27 12:34:56+00:00", "2026-11-27T12:34:56", "2026-02-30T12:34:56Z",
		"2026-11-27T12:34:56+24:00", "2026-11-27T12:34:56+00:60",
		"2026-11-27T1:34:56Z", "2026-11-27T12:34:56,123Z", "0000-01-01T00:00:00Z"} {
		if _, issues := ValidateTimestamp(invalid, []any{"body", "observed_at"}); len(issues) != 1 {
			t.Errorf("accepted invalid timestamp %v", invalid)
		}
	}
}
