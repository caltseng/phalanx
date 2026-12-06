package postgres

import "github.com/caltseng/phalanx/server/internal/testdb"

const queryTime = testdb.QueryTime
const queryState = testdb.QueryState
const queryRequest = testdb.QueryRequest

var seedQueries = testdb.SeedQueries

func ptr[T any](value T) *T { return &value }
