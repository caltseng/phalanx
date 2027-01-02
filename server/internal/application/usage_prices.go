package application

import (
	"errors"
	"math/big"
	"regexp"
	"strings"

	"github.com/caltseng/phalanx/server/internal/contract"
)

// Update the date whenever the table is checked against the source.
const (
	usagePriceDate   = "2027-01-01"
	usagePriceSource = "https://platform.claude.com/docs/en/about-claude/pricing"
)

// modelPrice holds US dollars per million tokens.
type modelPrice struct{ input, cacheWrite5m, cacheWrite1h, cacheRead, output string }

var usagePrices = map[string]modelPrice{
	"claude-fable-5-2":  {"8", "10", "16", "0.20", "40"},
	"claude-mythos-5-2": {"8", "10", "16", "0.20", "40"},
	"claude-fable-5-1":  {"10", "12.50", "20", "0.25", "50"},
	"claude-mythos-5-1": {"10", "12.50", "20", "0.25", "50"},
	"claude-fable-5":    {"10", "12.50", "20", "1", "50"},
	"claude-mythos-5":   {"10", "12.50", "20", "1", "50"},
	"claude-opus-5-6":   {"4", "5", "8", "0.20", "20"},
	"claude-opus-5-5":   {"4", "5", "8", "0.20", "20"},
	"claude-opus-5":     {"5", "6.25", "10", "0.50", "25"},
	"claude-opus-4-8":   {"5", "6.25", "10", "0.50", "25"},
	"claude-opus-4-7":   {"5", "6.25", "10", "0.50", "25"},
	"claude-opus-4-6":   {"5", "6.25", "10", "0.50", "25"},
	"claude-opus-4-5":   {"5", "6.25", "10", "0.50", "25"},
	"claude-sonnet-5-6": {"2", "2.50", "4", "0.10", "10"},
	"claude-sonnet-5-5": {"2", "2.50", "4", "0.10", "10"},
	"claude-sonnet-5":   {"2", "2.50", "4", "0.20", "10"},
	"claude-sonnet-4-6": {"3", "3.75", "6", "0.30", "15"},
	"claude-sonnet-4-5": {"3", "3.75", "6", "0.30", "15"},
	"claude-haiku-5-5":  {"0.10", "0.125", "0.20", "0.01", "0.50"},
	"claude-haiku-4-5":  {"1", "1.25", "2", "0.10", "5"},
}

// usagePricesOver100k replaces the standard price for requests whose prompt exceeds 100,000 tokens.
var usagePricesOver100k = map[string]modelPrice{
	"claude-haiku-5-5": {"0.50", "0.625", "1", "0.05", "2.50"},
}

var modelSnapshotDate = regexp.MustCompile(`-20[0-9]{6}$`)

// usageEstimate is display-only. It has an amount or the reason there is none.
type usageEstimate struct {
	Amount      string `json:"amount,omitempty"`
	Currency    string `json:"currency"`
	PriceDate   string `json:"price_date"`
	PriceSource string `json:"price_source"`
	Reason      string `json:"reason,omitempty"`
}

func newUsageEstimate(total *big.Rat, reason string) *usageEstimate {
	result := &usageEstimate{Currency: "USD", PriceDate: usagePriceDate, PriceSource: usagePriceSource, Reason: reason}
	if reason == "" {
		result.Amount = strings.TrimRight(strings.TrimRight(total.FloatString(9), "0"), ".")
	}
	return result
}

// estimateUsage prices Claude Code usage at published API prices; other runtimes have no estimate.
func estimateUsage(snapshot contract.UsageSnapshot) (*usageEstimate, error) {
	if snapshot.Runtime != claudeCodeRuntime {
		return nil, nil
	}
	if len(snapshot.ModelUsage) == 0 {
		return newUsageEstimate(nil, "This record has no usage by model"), nil
	}
	total := new(big.Rat)
	for _, entry := range snapshot.ModelUsage {
		if entry.Model == nil {
			return newUsageEstimate(nil, "The transcript does not name a model for every message"), nil
		}
		model := modelSnapshotDate.ReplaceAllString(*entry.Model, "")
		price, known := usagePrices[model]
		if long, exists := usagePricesOver100k[model]; exists && entry.Pricing == "over_100k" {
			price = long
		}
		tokens := entry.Tokens
		switch {
		case !known:
			return newUsageEstimate(nil, "No published price is recorded for "+*entry.Model), nil
		case entry.Pricing == "other":
			return newUsageEstimate(nil, "Some requests used fast, regional or another non-standard price"), nil
		case tokens.Input == nil || tokens.Output == nil || tokens.CacheRead == nil || tokens.CacheWrite == nil:
			return newUsageEstimate(nil, "Some messages have no recorded token count"), nil
		case entry.CacheWrite1h == nil:
			return newUsageEstimate(nil, "Some cache writes have no recorded lifetime"), nil
		}
		written, err := tokens.CacheWrite.Int64()
		if err != nil {
			return nil, err
		}
		hour, err := entry.CacheWrite1h.Int64()
		if err != nil {
			return nil, err
		}
		for _, part := range [][2]string{{string(*tokens.Input), price.input}, {string(*tokens.Output), price.output},
			{string(*tokens.CacheRead), price.cacheRead}, {string(*entry.CacheWrite1h), price.cacheWrite1h},
			{big.NewInt(written - hour).String(), price.cacheWrite5m}} {
			count, countOK := new(big.Rat).SetString(part[0])
			rate, rateOK := new(big.Rat).SetString(part[1])
			if !countOK || !rateOK {
				return nil, errors.New("Usage count or price is not decimal")
			}
			total.Add(total, count.Mul(count, rate))
		}
	}
	return newUsageEstimate(total.Quo(total, big.NewRat(1_000_000, 1)), ""), nil
}

// sumUsageEstimates totals the included sessions, or says why one of them prevents a total.
func sumUsageEstimates(sessions []usageSession) (*usageEstimate, error) {
	total, estimated, unpriced := new(big.Rat), 0, 0
	for _, session := range sessions {
		if !session.Included {
			continue
		}
		if session.Estimate == nil {
			unpriced++
			continue
		}
		if session.Estimate.Reason != "" {
			return session.Estimate, nil
		}
		amount, ok := new(big.Rat).SetString(session.Estimate.Amount)
		if !ok {
			return nil, errors.New("Usage estimate is not decimal")
		}
		total.Add(total, amount)
		estimated++
	}
	switch {
	case estimated == 0:
		return nil, nil
	case unpriced != 0:
		return newUsageEstimate(nil, "Some sessions ran in a runtime without an estimate"), nil
	}
	return newUsageEstimate(total, ""), nil
}
