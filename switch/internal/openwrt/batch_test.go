package openwrt

import (
	"regexp"
	"slices"
	"strings"
)

// batchOf is the lines of every section, in order, as one `uci batch` text.
func batchOf(sections []Section) (string, error) {
	var lines []string
	for _, s := range sections {
		l, err := s.Lines()
		if err != nil {
			return "", err
		}
		lines = append(lines, l...)
	}
	return strings.Join(lines, "\n") + "\n", nil
}

// renderBatch is Render as `uci batch` text.
func renderBatch(cfg Cfg, l Layout) (string, []string, error) {
	sections, notes, err := Render(cfg, l)
	if err != nil {
		return "", nil, err
	}
	batch, err := batchOf(sections)
	return batch, notes, err
}

var reOwned = regexp.MustCompile(`(?m)^set ` + Config + `\.(` + Prefix + `\w+)=`)

// owned is the section names (without the config) a batch writes, sorted.
func owned(batch string) []string {
	var out []string
	for _, m := range reOwned.FindAllStringSubmatch(batch, -1) {
		out = append(out, m[1])
	}
	slices.Sort(out)
	return slices.Compact(out)
}
