package engine

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"time"

	"nice.studio/mygo/internal/providers"
)

func allowedModel(model Obj) bool { return providers.Allowed(model) }

type modelTurn struct {
	s                                  *Server
	mid, nid, dir, branch, title, kind string
	gen                                int
	readOnly                           bool
	model, snapshot                    Obj
	head, candidateIdentity            string
	forbidden                          []string
}

func (t *modelTurn) verify(ctx context.Context) error {
	if ctx.Err() != nil {
		return ctx.Err()
	}
	s := t.s
	bad := fail("WORKSPACE_UNSAFE", "模型工作树或任务绑定已改变。")
	if !localDir(t.dir) || !strings.EqualFold(filepath.Dir(t.dir), s.treeRoot()) || strings.EqualFold(t.dir, s.repo) {
		return bad
	}
	m, e := s.one(`SELECT m.status,m.job_tree_cleaned,m.owner_generation,m.repo_root,m.repo_common_dir,w.snapshot_json,w.snapshot_sha256
 FROM missions m LEFT JOIN workflow_runs w USING(mission_id) WHERE m.mission_id=?`, t.mid)
	if e != nil {
		return e
	}
	if m == nil || m["repo_root"] != s.repo || m["repo_common_dir"] != s.common || num(m["owner_generation"]) != t.gen {
		return bad
	}
	if t.nid == "__planner__" && m["status"] == "planner_scope" {
		if !t.readOnly || m["snapshot_json"] != nil {
			return bad
		}
	} else {
		raw := str(m["snapshot_json"])
		manual := t.nid == ""
		if manual && (!t.readOnly || num(m["job_tree_cleaned"]) != 1 || (m["status"] != "completed" && m["status"] != "paused_for_human")) {
			return bad
		}
		if !manual && m["status"] != "running" || digest(raw) != m["snapshot_sha256"] {
			return bad
		}
		snap := decode(raw)
		if snap == nil || snap["mock_mode"] == true {
			return bad
		}
		if t.snapshot != nil && jsonText(t.snapshot) != jsonText(snap) {
			return bad
		}
		t.snapshot = snap
		if e = s.verifyPolicy(t.mid); e != nil {
			return e
		}
		if !manual {
			n, e := s.one("SELECT * FROM workflow_node_runs WHERE mission_id=? AND node_id=? ORDER BY attempt_no DESC LIMIT 1", t.mid, t.nid)
			if e != nil {
				return e
			}
			if n == nil || n["status"] != "running" || n["provider"] != t.model["provider"] || n["native_model"] != t.model["native_model"] {
				return bad
			}
			t.title, t.kind = str(n["title"]), str(n["kind"])
			if !t.readOnly {
				branch := str(n["candidate_branch"])
				if !strings.HasPrefix(branch, "nice/") || branch == s.branch || n["worktree_path"] != t.dir || t.branch != "" && branch != t.branch {
					return bad
				}
				t.branch = branch
			}
		}
	}
	s.gitMu.Lock()
	defer s.gitMu.Unlock()
	if t.readOnly {
		// A detached checkout has no branch to pass to worktree.verify.
		raw, e := s.git(ctx, t.dir, "rev-parse", "--show-toplevel", "--git-dir", "--git-common-dir")
		parts := strings.Split(strings.ReplaceAll(raw, "\r\n", "\n"), "\n")
		if e != nil || len(parts) != 3 || !strings.EqualFold(filepath.Clean(parts[0]), t.dir) || !strings.EqualFold(filepath.Clean(parts[2]), s.common) {
			return bad
		}
		metadata := filepath.Clean(parts[1])
		if !strings.EqualFold(filepath.Dir(metadata), filepath.Join(s.common, "worktrees")) {
			return bad
		}
		marker, e := os.ReadFile(filepath.Join(metadata, "gitdir"))
		if e != nil || !strings.EqualFold(filepath.Clean(strings.TrimSpace(string(marker))), filepath.Join(t.dir, ".git")) {
			return bad
		}
		head, e := os.ReadFile(filepath.Join(metadata, "HEAD"))
		sha := strings.TrimSpace(string(head))
		if e != nil || !commitID.MatchString(sha) || t.head != "" && sha != t.head {
			return bad
		}
		t.head = sha
		if t.nid == "" {
			cid := str(t.model["candidate_id"])
			rows, err := s.rows("SELECT * FROM workflow_candidates WHERE mission_id=? AND candidate_head_sha=? AND status IN ('active','ready_to_merge') AND (?='' OR candidate_id=?)", t.mid, sha, cid, cid)
			if err != nil || len(rows) != 1 || s.verifyCandidate(ctx, rows[0]) != nil {
				return bad
			}
			binding := digest(jsonText(rows[0]))
			if t.candidateIdentity != "" && binding != t.candidateIdentity {
				return bad
			}
			t.candidateIdentity = binding
		}
		return nil
	}
	wt, e := s.operation(ctx, t.dir, "worktree.verify", Obj{"expected_repo": s.repo, "root": s.treeRoot(), "protected": []string{s.branch}})
	if e != nil {
		return e
	}
	if wt["is_isolated_worktree"] != true || wt["branch"] != t.branch || !strings.EqualFold(str(wt["repo_common_dir"]), s.common) {
		return bad
	}
	return nil
}

func (t *modelTurn) images() ([][]byte, error) {
	input := obj(t.snapshot["inputs"])
	if input["reader"] != t.nid || input["visual"] != true {
		return nil, nil
	}
	row, e := t.s.one("SELECT files_json FROM workflow_inputs WHERE mission_id=?", t.mid)
	if e != nil {
		return nil, e
	}
	bad := fail("ATTACHMENT_UNREADABLE", "图片附件缺失、无效或与任务清单不符。")
	var docs []Obj
	manifest := arr(input["files"])
	if json.Unmarshal([]byte(str(row["files_json"])), &docs) != nil || len(docs) != len(manifest) || len(docs) > 4 {
		return nil, bad
	}
	images := [][]byte{}
	size := 0
	for i, d := range docs {
		entry := obj(manifest[i])
		for _, k := range []string{"name", "sha256", "mime"} {
			if str(d[k]) == "" || entry[k] != d[k] {
				return nil, bad
			}
		}
		data := str(d["data"])
		if len(data) > 640000 {
			return nil, bad
		}
		if d["mime"] == "text/plain" {
			continue
		}
		b, e := base64.StdEncoding.Strict().DecodeString(data)
		size += len(b)
		png := d["mime"] == "image/png" && bytes.HasPrefix(b, []byte("\x89PNG\r\n\x1a\n"))
		jpeg := d["mime"] == "image/jpeg" && bytes.HasPrefix(b, []byte{255, 216, 255})
		if e != nil || size > 480000 || (!png && !jpeg) || digest(string(b)) != entry["sha256"] {
			return nil, bad
		}
		images = append(images, b)
	}
	if len(images) == 0 {
		return nil, bad
	}
	return images, nil
}

func (s *Server) runModel(ctx context.Context, mid, nid string, generation int, model Obj, dir, prompt string, readOnly bool, progress func(string)) (string, Obj, error) {
	if s.mock || os.Getenv("NICE_ALLOW_LIVE_MODELS") == "0" {
		return "", nil, fail("LIVE_MODELS_DISABLED", "真实模型调用已关闭。")
	}
	if !allowedModel(model) {
		return "", nil, fail("LIVE_MODEL_REQUIRED", "节点指定的模型不在允许范围内。")
	}
	ctx, cancel := context.WithTimeout(ctx, 30*time.Minute)
	defer cancel()
	t := &modelTurn{s: s, mid: mid, nid: nid, gen: generation, model: model, dir: dir, readOnly: readOnly,
		forbidden: []string{s.common, s.dbPath, s.home, filepath.Join(dir, ".git"), filepath.Join(dir, ".nice")}}
	if e := t.verify(ctx); e != nil {
		return "", nil, e
	}
	images, e := t.images()
	if e != nil {
		return "", nil, e
	}
	s.count("providers." + str(model["provider"]))
	result, e := providers.Run(ctx, providers.Request{
		Model: model, Dir: dir, Prompt: prompt, ReadOnly: readOnly, Progress: progress, InlineImages: images,
		Forbidden: t.forbidden, Approve: t.authorize,
	})
	if ctx.Err() != nil {
		return "", result.Usage, ctx.Err()
	}
	if e != nil {
		return "", result.Usage, e
	}
	if e := t.verify(ctx); e != nil {
		return "", result.Usage, e
	}
	result.Usage["native_session_id"] = result.SessionID
	return result.Text, result.Usage, nil
}
