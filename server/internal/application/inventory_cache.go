package application

import (
	"sync"

	"github.com/caltseng/phalanx/server/internal/storage"
)

// inventoryCache keeps each registered Captain's decoded availability reports, so recurring
// Captain list reads transfer and decode only inventories that changed since the last read.
// An entry is reused only while the store's version for that Captain and this process's write
// generation for it are unchanged; PostgreSQL versions include the row's xmin, so writes by
// other instances also invalidate it. Inventory writes must go through App.CaptainHeartbeat.
type inventoryCache struct {
	mu          sync.Mutex
	generations map[string]uint64
	entries     map[string]cachedInventory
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

// changed runs after each inventory write returns, whether or not it committed.
func (c *inventoryCache) changed(id string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.generations == nil {
		c.generations = map[string]uint64{}
	}
	c.generations[id]++
}

// snapshot must be taken before the read transaction starts, so a write that commits during
// the read always leaves the entries cached by that read stale.
func (c *inventoryCache) snapshot() map[string]uint64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	generations := make(map[string]uint64, len(c.generations))
	for id, generation := range c.generations {
		generations[id] = generation
	}
	return generations
}

// reports matches sessionReports over every registered Captain's inventory.
func (c *inventoryCache) reports(tx storage.Tx, generations map[string]uint64) (map[sessionKey]string, error) {
	versions, err := tx.CaptainInventoryVersions()
	if err != nil {
		return nil, err
	}
	current := make(map[string]cachedInventory, len(versions))
	stale := []string{}
	c.mu.Lock()
	for _, version := range versions {
		entry, found := c.entries[version.ID]
		if found && entry.version == version.Version && entry.generation == generations[version.ID] {
			current[version.ID] = entry
		} else {
			stale = append(stale, version.ID)
		}
	}
	c.mu.Unlock()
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
			current[version.ID] = cachedInventory{version.Version, generations[version.ID], reports}
		}
	}
	c.mu.Lock()
	c.entries = current
	c.mu.Unlock()
	reports := map[sessionKey]string{}
	for _, version := range versions {
		for _, report := range current[version.ID].reports {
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
