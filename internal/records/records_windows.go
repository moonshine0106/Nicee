// Package records initializes the project schema on the caller’s connection.
package records

import (
	_ "embed"
	"errors"
	"nice.studio/mygo/internal/storedb"
	"strings"
)

//go:embed schema.sql
var schema string

func InitSchema(db *storedb.DB) error {
	if !db.InTransaction() {
		return errors.New("schema requires a transaction")
	}
	for _, s := range strings.Split(schema, ";") {
		sql := strings.TrimSpace(s)
		if sql == "" || strings.HasPrefix(strings.ToUpper(sql), "PRAGMA") {
			continue
		}
		if _, err := db.Execute(sql); err != nil {
			return err
		}
	}
	return nil
}
