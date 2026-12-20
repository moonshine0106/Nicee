package missiondb

import (
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

const testRepo = "D:/复习记录"

func TestDatabaseAliasesRejected(t *testing.T) {
	root, path, _ := sample(t)
	alias := filepath.Join(root, "unrelated.db")
	if err := os.Link(path, alias); err != nil {
		t.Skipf("hard links unavailable: %v", err)
	}
	if _, err := checkedPath(root, path); err == nil {
		t.Fatal("accepted aliased mission database")
	}
}

const testCommon = testRepo + "/.git"

func sample(t *testing.T) (root, path, hash string) {
	t.Helper()
	root = t.TempDir()
	hash = fmt.Sprintf("%x", sha256.Sum256([]byte(testCommon)))
	dir := filepath.Join(root, hash[:24])
	if err := os.Mkdir(dir, 0700); err != nil {
		t.Fatal(err)
	}
	path = filepath.Join(dir, "nice.db")
	if err := os.WriteFile(path, nil, 0600); err != nil {
		t.Fatal(err)
	}
	db, err := open(root, path, true, 200)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	for _, q := range []string{
		"CREATE TABLE missions (mission_id TEXT PRIMARY KEY,repo_root TEXT,repo_common_dir TEXT,target_branch TEXT,status TEXT,owner_generation INTEGER,supervisor_pid INTEGER,supervisor_create_time_ns INTEGER,worker_pid INTEGER,worker_create_time_ns INTEGER,job_tree_cleaned INTEGER)",
		"CREATE TABLE workflow_runs (mission_id TEXT PRIMARY KEY,snapshot_json TEXT)",
		"CREATE TABLE node_telemetry (id INTEGER PRIMARY KEY,mission_id TEXT,provider TEXT,duration_s REAL,total_tokens INTEGER,usage_observation TEXT)",
		"INSERT INTO missions VALUES('first','D:/复习记录','D:/复习记录/.git','main','completed',1,21,30000000000000001,9,51000000000000000,0)",
		"INSERT INTO missions SELECT 'child',repo_root,repo_common_dir,target_branch,status,2,21,30000000000000001,9,51000000000000000,0 FROM missions WHERE mission_id='first'",
		"INSERT INTO missions SELECT 'sibling',repo_root,repo_common_dir,target_branch,status,1,21,30000000000000001,9,51000000000000001,0 FROM missions WHERE mission_id='first'",
		"INSERT INTO missions SELECT 'planner',repo_root,repo_common_dir,target_branch,'planner_scope',1,21,30000000000000001,9,51000000000000001,0 FROM missions WHERE mission_id='first'",
		"INSERT INTO missions SELECT 'empty',repo_root,repo_common_dir,target_branch,status,1,21,30000000000000001,9,51000000000000001,0 FROM missions WHERE mission_id='first'",
		`INSERT INTO workflow_runs VALUES ('first','{}'),('child','{"parent_mission_id":"first"}')`,
		"INSERT INTO node_telemetry VALUES(1,'first','a',1.25,20,'observed'),(2,'child','a',2.0,NULL,'unknown'),(3,'child','a',0,12,'estimated'),(4,'sibling','b',0,NULL,'unknown'),(5,'planner','a',3,0,'observed')",
	} {
		if _, err = db.Execute(q); err != nil {
			t.Fatal(err)
		}
	}
	return
}
func TestBill(t *testing.T) {
	root, _, hash := sample(t)
	bill, err := Bill(root, testRepo, testCommon, hash, "child")
	if err != nil {
		t.Fatal(err)
	}
	c, l, p := bill["current"].(record), bill["lineage"].(record), bill["project"].(record)
	if c["calls"] != int64(2) || c["measured_tokens"] != nil || c["estimated_tokens"] != int64(12) ||
		l["calls"] != int64(3) || l["duration_s"] != 3.25 || l["measured_tokens"] != int64(20) || l["tasks"] != 2 ||
		p["tasks"] != 4 || p["covered"] != 3 || p["calls"] != int64(5) || bill["planning_calls"] != int64(1) ||
		len(bill["providers"].([]record)) != 2 {
		t.Fatalf("%+v", bill)
	}
	for _, id := range []string{"planner", "missing", "' OR 1=1 --"} {
		if _, err := Bill(root, testRepo, testCommon, hash, id); err == nil {
			t.Fatal("bad mission", id)
		}
	}
	if _, err := Bill(root, testRepo+"-other", testCommon, hash, "child"); err == nil {
		t.Fatal("wrong checkout")
	}
}
func TestCleanupMatchesGenerationAndOwner(t *testing.T) {
	root, path, _ := sample(t)
	owner := Owner{21, 30000000000000001, 9, 51000000000000000}
	entries := []Entry{{path, "first", 1}, {path, "child", 1}, {path, "sibling", 1}}
	if err := Persist(root, entries, owner, true); err != nil {
		t.Fatal(err)
	}
	db, err := open(root, path, false, 200)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	ids, err := db.Execute("SELECT mission_id FROM missions WHERE job_tree_cleaned=1")
	if err != nil || len(ids.Rows) != 1 || ids.Rows[0][0] != "first" {
		t.Fatalf("%v: %v", err, ids)
	}
	if err = Persist(t.TempDir(), entries, owner, true); err == nil {
		t.Fatal("accepted unrelated database")
	}
	if err = Persist(root, []Entry{{path, "child", 0}}, owner, true); err == nil {
		t.Fatal("accepted missing generation")
	}
}

func TestExistingOnlyAndCleanupRollback(t *testing.T) {
	root, path, _ := sample(t)
	db, err := open(root, path, true, 200)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = db.Execute("CREATE TRIGGER fail_late BEFORE UPDATE ON missions WHEN NEW.mission_id='child' BEGIN SELECT RAISE(ABORT,'stop'); END"); err != nil {
		t.Fatal(err)
	}
	db.Close()
	entries := []Entry{{path, "first", 1}, {path, "child", 2}}
	if err = Persist(root, entries, Owner{21, 30000000000000001, 9, 51000000000000000}, true); err == nil {
		t.Fatal("partial cleanup accepted")
	}
	db, err = open(root, path, false, 200)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	if _, err = db.Execute("UPDATE missions SET job_tree_cleaned=1"); err == nil {
		t.Fatal("bill connection writable")
	}
	changed, err := db.Execute("SELECT sum(job_tree_cleaned) FROM missions")
	if err != nil || changed.Rows[0][0] != int64(0) {
		t.Fatal(changed, err)
	}
}
