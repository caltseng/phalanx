package contract

import (
	"encoding/json"
	"time"
)

var quarantineSHA = compileTextPattern(`^[0-9a-f]{40}$`)

type QuarantineTest struct {
	Test   string `json:"test"`
	Runner string `json:"runner"`
}

type QuarantineMonitor struct {
	Fix      string           `json:"fix"`
	MergedAt string           `json:"merged_at"`
	Required int64            `json:"required"`
	Tests    []QuarantineTest `json:"tests"`
}

func (v *validator) quarantineMonitor(input any, at []any) *QuarantineMonitor {
	body, ok := object(input)
	if !ok {
		v.issue("Input should be a valid object", at)
		return nil
	}
	result := &QuarantineMonitor{Required: 20}
	if x, ok := v.required(body, "fix", at); ok {
		result.Fix = v.text(x, location(at, "fix"), false, 40, 40, quarantineSHA)
	}
	if x, ok := v.required(body, "merged_at", at); ok {
		where := location(at, "merged_at")
		result.MergedAt = v.text(x, where, false, 1, 40, nil)
		stamp, err := time.Parse(time.RFC3339Nano, result.MergedAt)
		if err != nil {
			v.issue("Expected an RFC3339 merge timestamp", where)
		} else {
			result.MergedAt = stamp.UTC().Format(time.RFC3339Nano)
		}
	}
	if x, ok := body["required"]; ok {
		where := location(at, "required")
		n := v.strictInteger(x, where, 1)
		if n != "" {
			var err error
			result.Required, err = n.Int64()
			if err != nil {
				v.issue("Required count is out of range", where)
			}
		}
	}
	if x, ok := v.required(body, "tests", at); ok {
		where := location(at, "tests")
		rows, ok := x.([]any)
		if !ok || len(rows) == 0 || len(rows) > 50 {
			v.issue("Specify 1 to 50 test and runner pairs", where)
		} else {
			seen := map[QuarantineTest]bool{}
			for index, row := range rows {
				entry, ok := object(row)
				pos := location(where, index)
				if !ok {
					v.issue("Expected a test and runner pair", pos)
					continue
				}
				test := QuarantineTest{
					Test:   v.text(entry["test"], location(pos, "test"), false, 1, 512, nil),
					Runner: v.text(entry["runner"], location(pos, "runner"), false, 1, 100, nil),
				}
				if seen[test] {
					v.issue("Duplicate test and runner pair", pos)
				}
				seen[test] = true
				result.Tests = append(result.Tests, test)
				v.extras(ObjectKeys(entry), []string{"test", "runner"}, pos)
			}
		}
	}
	v.extras(ObjectKeys(body), []string{"fix", "merged_at", "required", "tests"}, at)
	return result
}

type SoakResult struct {
	QuarantineTest
	Replica int64  `json:"replica"`
	Outcome string `json:"outcome"`
}

type SoakObservation struct {
	ExpectedVersion json.Number  `json:"expected_version"`
	RunID           int64        `json:"run_id"`
	RunNumber       int64        `json:"run_number"`
	Attempt         int64        `json:"attempt"`
	Results         []SoakResult `json:"results"`
}

func ValidateSoakObservation(input any, keys []string) (SoakObservation, []Issue) {
	body, ok := object(input)
	at := []any{"body"}
	if !ok {
		return SoakObservation{}, modelIssue(at)
	}
	var result SoakObservation
	v := validator{}
	number := func(x any, pos []any) int64 {
		n := v.strictInteger(x, pos, 1)
		value, err := n.Int64()
		if n != "" && err != nil {
			v.issue("Integer is out of range", pos)
		}
		return value
	}
	result.ExpectedVersion = v.strictInteger(body["expected_version"], location(at, "expected_version"), 1)
	result.RunID = number(body["run_id"], location(at, "run_id"))
	result.RunNumber = number(body["run_number"], location(at, "run_number"))
	result.Attempt = number(body["attempt"], location(at, "attempt"))
	rows, ok := body["results"].([]any)
	if !ok || len(rows) > 12800 {
		v.issue("Expected a bounded list of test results", location(at, "results"))
	}
	for i, row := range rows {
		pos := location(location(at, "results"), i)
		entry, ok := object(row)
		if !ok {
			v.issue("Expected a result object", pos)
			continue
		}
		result.Results = append(result.Results, SoakResult{
			QuarantineTest: QuarantineTest{
				Test:   v.text(entry["test"], location(pos, "test"), false, 1, 512, nil),
				Runner: v.text(entry["runner"], location(pos, "runner"), false, 1, 100, nil),
			},
			Replica: number(entry["replica"], location(pos, "replica")),
			Outcome: v.choice(entry["outcome"], location(pos, "outcome"), []string{"pass", "fail"}),
		})
		v.extras(ObjectKeys(entry), []string{"test", "runner", "replica", "outcome"}, pos)
	}
	v.extras(keys, []string{"expected_version", "run_id", "run_number", "attempt", "results"}, at)
	return result, v.issues
}
