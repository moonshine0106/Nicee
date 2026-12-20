package engine

import (
	"fmt"
	"nice.studio/mygo/internal/storedb"
	"testing"
)

// Interleave a commit on a second connection immediately after the first SELECT.
// No sleeps or assumptions about scheduler timing.
type interruptedView struct {
	viewQueries
	commit func() error
}

func (v *interruptedView) one(query string, args ...any) (Obj, error) {
	row, err := v.viewQueries.one(query, args...)
	if err == nil && v.commit != nil {
		err = v.commit()
		v.commit = nil
	}
	return row, err
}

func TestSnapshotDuringConcurrentCompletion(t *testing.T) {
	s := viewFixture(t)
	const mid = "msn_abcdef123456"
	for _, sql := range []string{
		"UPDATE missions SET status='running'",
		"UPDATE workflow_runs SET status='running'",
		`INSERT INTO workflow_node_runs(id,mission_id,node_id,kind,title,status,provider,native_model,reasoning_level)
 VALUES('x','msn_abcdef123456','n','execute','write','running','mock','offline','high')`,
	} {
		if err := s.exec(sql); err != nil {
			t.Fatal(err)
		}
	}
	writer, err := storedb.OpenExisting(s.dbPath, 1000)
	if err != nil {
		t.Fatal(err)
	}
	defer writer.Close()
	err = s.readView(func(q viewQueries) error {
		v := &interruptedView{viewQueries: q, commit: func() error {
			return writer.Tx(func(db *storedb.DB) error {
				if err := flowStatus(db, mid, 1, "completed", ""); err != nil {
					return err
				}
				if _, err := db.Execute("UPDATE workflow_node_runs SET status='completed' WHERE id='x'"); err != nil {
					return err
				}
				_, err := db.Execute(`INSERT INTO workflow_candidates(candidate_id,mission_id,node_id,branch_name,worktree_path,target_base_commit_sha,worktree_start_commit_sha,candidate_head_sha,diff_sha256,status,created_at,updated_at)
 VALUES('c','msn_abcdef123456','n','nice/a','tree','abc','abc','def','diff','merged','','')`)
				return err
			})
		}}
		d, err := s.readDetail(v, mid, 0, 200, false)
		if err != nil {
			return err
		}
		if v.commit != nil || d.mission["status"] != "running" || d.run["status"] != "running" || len(d.nodes) != 1 || d.nodes[0]["status"] != "running" || len(d.candidates) != 0 {
			return fmt.Errorf("partial snapshot: %v %v %v %d", d.mission["status"], d.run["status"], d.nodes, len(d.candidates))
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}
	d, err := s.detail(mid)
	run := obj(d["workflow_run"])
	if err != nil || obj(d["summary"])["status"] != "completed" || run["status"] != "completed" || len(arr(run["candidates"])) != 1 || obj(arr(run["nodes"])[0])["status"] != "completed" {
		t.Fatalf("new snapshot: %v %v", d, err)
	}
}

func TestSnapshotEvidenceBatches(t *testing.T) {
	s := viewFixture(t)
	const mid = "msn_abcdef123456"
	for i := 0; i < 33; i++ {
		cid := fmt.Sprintf("c%02d", i)
		if e := s.exec(`INSERT INTO workflow_candidates(candidate_id,mission_id,node_id,branch_name,worktree_path,target_base_commit_sha,worktree_start_commit_sha,candidate_head_sha,diff_sha256,status,created_at,updated_at)
 VALUES(?,?,?,?,'tree','abc','abc','def','diff','merged','','')`, cid, mid, cid, cid); e != nil {
			t.Fatal(e)
		}
		for _, idx := range []int{1, 0} {
			gate := fmt.Sprint(cid, idx)
			if e := s.exec(`INSERT INTO workflow_candidate_gates(gate_evidence_id,mission_id,candidate_id,gate_id,gate_index,gate_commands_sha256,candidate_head_sha,passed,exit_code,sandbox_backend,sandbox_enforced,network_policy,worktree_clean_after,created_at)
 VALUES(?,?,?,?,?,'','def',1,0,'',1,'',1,'')`, gate, mid, cid, gate, idx); e != nil {
				t.Fatal(e)
			}
		}
		head, sha := "def", digest(jsonText([]string{cid + "0", cid + "1"}))
		if i == 1 {
			head = "other"
		}
		if i == 2 {
			sha = "old"
		}
		if err := s.exec("INSERT INTO workflow_web_checks VALUES(?,?,?,?)", cid, head, sha, jsonText(Obj{"status": "passed", "tag": cid, "image": "private"})); err != nil {
			t.Fatal(err)
		}
	}
	d, err := s.detail(mid)
	if err != nil {
		t.Fatal(err)
	}
	candidates := arr(obj(d["workflow_run"])["candidates"])
	if len(candidates) != 33 {
		t.Fatal(len(candidates))
	}
	for i, raw := range candidates {
		c := obj(raw)
		cid := fmt.Sprintf("c%02d", i)
		gates := arr(c["gates"])
		if c["candidate_id"] != cid || len(gates) != 2 || obj(gates[0])["gate_id"] != cid+"0" || obj(gates[1])["gate_id"] != cid+"1" {
			t.Fatalf("order or binding: %s %v", cid, gates)
		}
		web := obj(c["web"])
		if i == 1 || i == 2 {
			if web != nil {
				t.Fatalf("%s stale report", cid)
			}
		} else if web["tag"] != cid || web["image"] != nil {
			t.Fatalf("%s web: %v", cid, web)
		}
	}
}

func TestSnapshotApprovalGeneration(t *testing.T) {
	s := viewFixture(t)
	const mid = "msn_abcdef123456"
	if err := s.exec("UPDATE missions SET status='running'"); err != nil {
		t.Fatal(err)
	}
	p := &prompt{ctx: t.Context(), dto: Obj{"mission_id": mid, "owner_generation": 1, "approval_id": "a"}}
	s.prompts = map[string]*prompt{"a": p}
	for _, gen := range []int{1, 2} {
		if err := s.exec("UPDATE missions SET owner_generation=?", gen); err != nil {
			t.Fatal(err)
		}
		d, err := s.detail(mid)
		if err != nil || (obj(d["pending_approval"]) != nil) != (gen == 1) {
			t.Fatalf("%d: %v %v", gen, d, err)
		}
	}
}
