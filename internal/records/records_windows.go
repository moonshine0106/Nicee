// Package records owns the parameterized queries for project history and run creation.
package records

import (
	"bytes"
	_ "embed"
	"encoding/json"
	"errors"
	"nice.studio/mygo/internal/storedb"
	"strings"
)

//go:embed queries.json
var source []byte

//go:embed schema.sql
var schema string
var queries map[string]string

func init() {
	if err := json.Unmarshal(source, &queries); err != nil {
		panic(err)
	}
}

func Handle(db *storedb.DB, op string, raw json.RawMessage) (any, error) {
	if op == "records.schema" {
		if !db.InTransaction() {
			return nil, errors.New("schema requires a transaction")
		}
		for _, s := range strings.Split(schema, ";") {
			sql := strings.TrimSpace(s)
			if sql == "" || strings.HasPrefix(strings.ToUpper(sql), "PRAGMA") {
				continue
			}
			if _, err := db.Execute(sql); err != nil {
				return nil, err
			}
		}
		return true, nil
	}
	sql, ok := queries[op]
	if !ok {
		return nil, errors.New("unknown record operation")
	}
	var p struct {
		Args []any `json:"args"`
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	if err := dec.Decode(&p); err != nil {
		return nil, err
	}
	return db.Execute(sql, p.Args...)
}
