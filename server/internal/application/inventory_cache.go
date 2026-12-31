package application

import (
	"sync"

	"github.com/caltseng/phalanx/server/internal/storage"
)

// inventoryCache keeps each registered Captain's decoded availability reports, so recurring
// Captain list reads transfer and decode only inventories that changed since the last read.
// Each inventory write is bracketed by begin and its returned end, which mark it in flight and
// bump its generation on both sides. A read stores or reuses an entry only when that Captain had
// no write in flight and the same generation both before the read transaction started and after
// its snapshot was taken, so no local write can commit between the two observations. The store's
// version must also match; PostgreSQL versions include the row's xmin, so writes by other
// instances invalidate entries too. Inventory writes must go through App.CaptainHeartbeat.
type inventoryCache struct {
	mu      sync.Mutex
	writes  map[string]inventoryWrites
	entries map[string]cachedInventory
}

type inventoryWrites struct {
	generation uint64
	inFlight   int
}

type cachedInventory struct {
	version    string
	generation uint64
	reports    []inventoryReport
}

type inventoryReport struct {
	key          sessionKey
	availability string
}

// begin runs before an inventory write starts; call the returned end after it returns,
// whether or not it committed.
func (c *inventoryCache) begin(id string) (end func()) {
	c.bump(id, 1)
	return func() { c.bump(id, -1) }
}

func (c *inventoryCache) bump(id string, inFlight int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.writes == nil {
		c.writes = map[string]inventoryWrites{}
	}
	writes := c.writes[id]
	writes.generation++
	writes.inFlight += inFlight
	c.writes[id] = writes
}

// snapshot must be taken before the read transaction starts.
func (c *inventoryCache) snapshot() map[string]inventoryWrites {
	c.mu.Lock()
	defer c.mu.Unlock()
	writes := make(map[string]inventoryWrites, len(c.writes))
	for id, state := range c.writes {
		writes[id] = state
	}
	return writes
}

// reports matches sessionReports over every registered Captain's inventory.
func (c *inventoryCache) reports(tx storage.Tx, before map[string]inventoryWrites) (map[sessionKey]string, error) {
	versions, err := tx.CaptainInventoryVersions()
	if err != nil {
		return nil, err
	}
	// This query has fixed the transaction's snapshot, so a Captain whose write state matches
	// before had no local write commit between the snapshot and the earlier observation.
	current := make(map[string]cachedInventory, len(versions))
	stable := make(map[string]bool, len(versions))
	stale := []string{}
	c.mu.Lock()
	for _, version := range versions {
		prior, now := before[version.ID], c.writes[version.ID]
		stable[version.ID] = prior == now && now.inFlight == 0
		entry, found := c.entries[version.ID]
		if stable[version.ID] && found && entry.version == version.Version && entry.generation == now.generation {
			current[version.ID] = entry
		} else {
			stale = append(stale, version.ID)
		}
	}
	c.mu.Unlock()
	fetched := map[string]cachedInventory{}
	if len(stale) > 0 {
		inventories, err := tx.CaptainInventoriesByID(stale)
		if err != nil {
			return nil, err
		}
		for _, version := range versions {
			if _, cached := current[version.ID]; cached {
				continue
			}
			raw, found := inventories[version.ID]
			if !found {
				continue
			}
			reports, err := inventoryReports(storage.CaptainInventory{Session: version.Session, SessionsJSON: raw})
			if err != nil {
				return nil, err
			}
			fetched[version.ID] = cachedInventory{version.Version, before[version.ID].generation, reports}
		}
	}
	c.mu.Lock()
	entries := make(map[string]cachedInventory, len(versions))
	for id, entry := range current {
		entries[id] = entry
	}
	for id, entry := range fetched {
		if stable[id] {
			entries[id] = entry
		}
	}
	c.entries = entries
	c.mu.Unlock()
	reports := map[sessionKey]string{}
	for _, version := range versions {
		entry, found := current[version.ID]
		if !found {
			entry = fetched[version.ID]
		}
		for _, report := range entry.reports {
			reports[report.key] = report.availability
		}
	}
	return reports, nil
}

func inventoryReports(inventory storage.CaptainInventory) ([]inventoryReport, error) {
	sessions, err := storedSessions(inventory.SessionsJSON)
	if err != nil {
		return nil, err
	}
	reports := make([]inventoryReport, 0, len(sessions))
	for _, report := range sessions {
		availability := textValue(report.Availability)
		if availability != "present" && availability != "missing" && availability != "deleted" {
			continue
		}
		runtime := ""
		if present(report.Runtime) {
			runtime = *report.Runtime
		} else {
			runtime = recordedSessionKey(inventory.Session, "").runtime
		}
		reports = append(reports, inventoryReport{recordedSessionKey(report.ID, runtime), availability})
	}
	return reports, nil
}
