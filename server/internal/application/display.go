package application

import (
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

var titleLineBreak = regexp.MustCompile("[\n\r\v\f\u0085\u2028\u2029]")

func shortTitle(goal string, limit int) string {
	line := ""
	for _, value := range titleLineBreak.Split(goal, -1) {
		value = strings.TrimSpace(value)
		if value != "" {
			line = strings.TrimSpace(strings.TrimLeft(value, "#*-> "))
			break
		}
	}
	sentence, previous := line, rune(0)
	for index, value := range line {
		if (previous == '.' || previous == '!' || previous == '?') && unicode.IsSpace(value) {
			sentence = line[:index]
			break
		}
		previous = value
	}
	sentence = strings.TrimSpace(sentence)
	if sentence == "" {
		sentence = line
	}
	if sentence == "" {
		sentence = "Untitled"
	}
	if utf8.RuneCountInString(sentence) <= limit {
		return sentence
	}
	cut := firstRunes(sentence, limit-1)
	if strings.Contains(strings.TrimSpace(cut), " ") {
		trimmed := strings.TrimRightFunc(cut, unicode.IsSpace)
		last := -1
		for index, value := range trimmed {
			if unicode.IsSpace(value) {
				last = index
			}
		}
		if last >= 0 {
			cut = strings.TrimRightFunc(trimmed[:last], unicode.IsSpace)
		}
	}
	return strings.TrimRight(cut, " ,;:-") + "\u2026"
}

var displayedSecret = regexp.MustCompile(`[^\p{L}\p{N}_]((?:gh[pousr]_|github_pat_)[A-Za-z0-9_]+|(?i:(?:bearer|basic) +[^ ]+|(?:[a-z][a-z0-9]*[_-])*(?:token|secret|password|lease|(?:api|secret)[_-]?key)["']? *[:=] *(?:"[^"]*"|'[^']*'|[^ ]+)))`)

func redactReason(value string, preserveClauseDelimiters bool) string {
	value = " " + strings.Join(strings.Fields(value), " ")
	var text strings.Builder
	written := 1
	for offset := 0; ; {
		match := displayedSecret.FindStringSubmatchIndex(value[offset:])
		if match == nil {
			if written == 1 {
				return value[1:]
			}
			text.WriteString(value[written:])
			return text.String()
		}
		start, end := offset+match[2], offset+match[1]
		text.WriteString(value[written:start])
		text.WriteString("[redacted]")
		if preserveClauseDelimiters {
			secret := value[start:end]
			text.WriteString(secret[len(strings.TrimRight(secret, ".,;")):])
		}
		written = end
		// The last rune can also serve as the next secret's leading delimiter.
		_, size := utf8.DecodeLastRuneInString(value[:end])
		offset = end - size
	}
}

func reasonText(value string, limit int) string {
	value = redactReason(value, false)
	if utf8.RuneCountInString(value) > limit {
		value = firstRunes(value, limit-1) + "\u2026"
	}
	return value
}

const writerURLWord = `[^\s\p{Z}\v\x{85}\x{1c}-\x{1f}]+`

var writerNameURL = regexp.MustCompile(writerURLWord + `://` + writerURLWord)
var writerNameLeadIn = regexp.MustCompile(`(?i)^(?:(?:please|give|provide|newly|created|the|a|an) +)+`)

func writerSessionName(goal string) string {
	text := writerNameURL.ReplaceAllString(goal, "[redacted]")
	text = strings.Map(func(r rune) rune {
		if !unicode.IsGraphic(r) {
			return ' '
		}
		return r
	}, text)
	text = writerNameLeadIn.ReplaceAllString(redactReason(text, false), "")
	if text == "" {
		text = "Phalanx task"
	}
	const marker = " [phx]"
	return shortTitle(text, 40-len(marker)) + marker
}
