package contract

import (
	"testing"
)

func TestCanonicalUnicodeDefaultsPresenceAndRetiredField(t *testing.T) {
	value, keys, err := Decode([]byte(`{"repository_id":"repo","goal":" \u96ea \ud83d\ude80 \u001c "}`))
	if err != nil {
		t.Fatal(err)
	}
	request, issues := ValidateIntake(value, keys)
	if len(issues) != 0 || request.Goal != "雪 🚀 \x1c" {
		t.Fatal(request, issues)
	}
	material := request.Material()
	material["runner_affinity"] = nil
	text, err := Canonical(material)
	expected := `{"acceptance_criteria":[],"context_links":[],"dependencies":[],"goal":"\u96ea \ud83d\ude80 \u001c","label":null,"priority":"normal","publication_mode":"ready","repository_id":"repo","runner_affinity":null,"target":"checked_in","target_branch":null}`
	if err != nil || text != expected {
		t.Fatal(text, err)
	}
	value, keys, err = Decode([]byte(text))
	if err != nil {
		t.Fatal(err)
	}
	if _, issues := ValidateIntake(value, keys); len(issues) != 1 || issues[0].Loc[1] != "runner_affinity" {
		t.Fatal("internal null leaked into public contract", issues)
	}
}

func TestCanonicalIntakeMaterialIncludesPopulatedOptionalFields(t *testing.T) {
	value, keys, err := Decode([]byte(`{"repository_id":"repo","goal":"Audit","target_branch":"main","label":"batch","context_links":["link"],"acceptance_criteria":["done"],"dependencies":[{"upstream_id":"other","milestone":"ready_for_check_in"}]}`))
	if err != nil {
		t.Fatal(err)
	}
	request, issues := ValidateIntake(value, keys)
	if len(issues) != 0 {
		t.Fatal(issues)
	}
	text, err := Canonical(request.Material())
	expected := `{"acceptance_criteria":["done"],"context_links":["link"],"dependencies":[{"milestone":"ready_for_check_in","upstream_id":"other"}],"goal":"Audit","label":"batch","priority":"normal","publication_mode":"ready","repository_id":"repo","target":"checked_in","target_branch":"main"}`
	if err != nil || text != expected {
		t.Fatal(text, err)
	}
}

func TestNoNumericCoercionOrPrecisionLoss(t *testing.T) {
	value, keys, err := Decode([]byte(`{"repository_id":"repo","goal":9007199254740993}`))
	if err != nil {
		t.Fatal(err)
	}
	_, issues := ValidateIntake(value, keys)
	if len(issues) != 1 || issues[0].Loc[1] != "goal" {
		t.Fatal(issues)
	}
}

func TestNativeTextValidationKeepsPublicIssues(t *testing.T) {
	for _, test := range []struct {
		name    string
		value   any
		pattern *textPattern
		min     int
		max     int
		want    string
	}{
		{"type", 42, nil, 0, 0, "Input should be a valid string"},
		{"minimum", "\u00a0 ", nil, 1, 0, "String should have at least 1 character"},
		{"maximum", "雪雪", nil, 0, 1, "String should have at most 1 characters"},
		{"pattern", "bad!", identifier, 0, 0, "String should match pattern '" + IdentifierPattern + "'"},
		{"nonspace", "\u2009", nonspace, 0, 0, "String should match pattern '\\S'"},
		{"URL", "https://ho\u2009st/", urlText, 0, 0, "String should match pattern '" + URLPattern + "'"},
	} {
		t.Run(test.name, func(t *testing.T) {
			v := validator{}
			loc := []any{"body", "field"}
			v.text(test.value, loc, true, test.min, test.max, test.pattern)
			if len(v.issues) != 1 || v.issues[0].Msg != test.want ||
				len(v.issues[0].Loc) != 2 || v.issues[0].Loc[0] != "body" || v.issues[0].Loc[1] != "field" {
				t.Fatalf("issues = %+v", v.issues)
			}
		})
	}
}

func TestDuplicateJSONLastWinsAndExtras(t *testing.T) {
	value, keys, err := Decode([]byte(`{"repository_id":"repo","goal":"old","z":1,"a":2,"goal":"new"}`))
	if err != nil {
		t.Fatal(err)
	}
	request, issues := ValidateIntake(value, keys)
	if request.Goal != "new" || len(issues) != 2 || issues[0].Loc[1] != "a" || issues[1].Loc[1] != "z" {
		t.Fatal(request, issues)
	}
}
