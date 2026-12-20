package engine

import (
	"bytes"
	"context"
	"encoding/base64"
	"image"
	"image/jpeg"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestWebStepIntegrity(t *testing.T) {
	text := "网页步骤：点击 #finish；检查 #summary 包含「已完成 1 次」；刷新；检查 #summary 包含「已完成 1 次」"
	_, plan, err := webPlan(text, text)
	if err != nil || len(plan) != 4 || plan[3]["expected"] != "已完成 1 次" {
		t.Fatal(plan, err)
	}
	observations := []Obj{}
	for i, step := range plan {
		observations = append(observations, Obj{"index": i + 1, "action": step["action"], "target": str(step["target"]), "expected": "点击完成", "actual": "已完成", "status": "passed"})
	}
	result := Obj{"steps": observations, "status": "passed"}
	if webReport("index.html", plan, result)["status"] != "passed" {
		t.Fatal("valid observations rejected")
	}
	observations[2]["action"] = "click"
	if webReport("index.html", plan, result)["status"] == "passed" {
		t.Fatal("mismatched observation passed")
	}
	if _, _, err = webPlan("", "网页步骤：点击 #finish；执行代码"); err == nil {
		t.Fatal("unsafe step")
	}
	if _, _, err = webPlan("", "网页步骤：点击 #finish"); err == nil {
		t.Fatal("missing assertion")
	}
}
func TestWebAssetFiltering(t *testing.T) {
	oid := strings.Repeat("0", 40)
	tree := []byte{}
	for _, name := range []string{"index.html", "assets/a.css", ".env.json", "folder/.git/a.js", "secrets.json", "private/config.json", "../page.html", "unsafe\\a.js", "a.pem", "package.json"} {
		tree = append(tree, []byte("100644 blob "+oid+" 42\t"+name+"\x00")...)
	}
	tree = append(tree, []byte("120000 blob "+oid+" 2\tlink.html\x00")...)
	files := webAssets(tree)
	if len(files) != 2 || webEntry(files, nil) != "index.html" {
		t.Fatal(files)
	}
}
func TestWebScreenshots(t *testing.T) {
	s := viewFixture(t)
	c := Obj{"candidate_id": "c", "candidate_head_sha": "abc"}
	var buf bytes.Buffer
	if err := jpeg.Encode(&buf, image.NewRGBA(image.Rect(0, 0, 2, 2)), nil); err != nil {
		t.Fatal(err)
	}
	text := base64.StdEncoding.EncodeToString(buf.Bytes())
	hash, err := s.webImage(c, true, text, "")
	if err != nil {
		t.Fatal(err)
	}
	if existing, err := s.webImage(c, true, "", hash); err != nil || existing != text {
		t.Fatal(err)
	}
	if _, err = s.webImage(c, true, "", "wrong"); err == nil {
		t.Fatal("mismatched image")
	}
	if _, err = s.webImage(c, true, "aW52YWxpZA==", ""); err == nil {
		t.Fatal("invalid image")
	}
}

type webFixtureWriter func(Obj)

func (w webFixtureWriter) Write(b []byte) (int, error) { w(decode(string(b))); return len(b), nil }

func TestWebCommittedPreviewAndIteration(t *testing.T) {
	ctx := context.Background()
	root := t.TempDir()
	repo := filepath.Join(root, "repo")
	// Loose Git objects are read-only on Windows. Restore writability on the
	// private fixture before testing.TempDir removes it.
	t.Cleanup(func() {
		_ = filepath.WalkDir(repo, func(path string, entry os.DirEntry, err error) error {
			if err == nil && entry.Type().IsRegular() {
				return os.Chmod(path, 0600)
			}
			return err
		})
	})
	if err := os.Mkdir(repo, 0700); err != nil {
		t.Fatal(err)
	}
	git := func(args ...string) string {
		t.Helper()
		cmd := exec.Command("git", "-C", repo, "-c", "core.hooksPath=NUL", "-c", "user.name=Nice", "-c", "user.email=test@local.invalid", "-c", "commit.gpgsign=false")
		cmd.Args = append(cmd.Args, args...)
		cmd.Env = append(os.Environ(), "GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=NUL")
		data, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatal(err, string(data))
		}
		return strings.TrimSpace(string(data))
	}
	write := func(name, data string) {
		t.Helper()
		if err := os.WriteFile(filepath.Join(repo, name), []byte(data), 0600); err != nil {
			t.Fatal(err)
		}
	}
	git("init", "-b", "main")
	write("index.html", "old")
	git("add", "index.html")
	git("commit", "-m", "old")
	base := git("rev-parse", "HEAD")
	git("checkout", "-b", "nice/new")
	write("index.html", "committed\n")
	write("credentials.json", "private")
	write("authdata.json", `{"password":"secret"}`)
	git("add", ".")
	git("commit", "-m", "new")
	head := git("rev-parse", "HEAD")
	git("checkout", "main")
	s := &Server{ctx: ctx, stateDir: filepath.Join(root, "state"), out: io.Discard, stats: map[string]int{}}
	if _, err := s.bind(ctx, Obj{"repo_path": repo, "workspace_handle": "w_view"}); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { s.db.Close() })
	c := Obj{"candidate_head_sha": head, "files_changed_json": `["index.html"]`}
	access, err := s.webServe(ctx, c, "")
	if err != nil {
		t.Fatal(err)
	}
	defer access.stop()
	client := &http.Client{Transport: &http.Transport{}, Timeout: 10 * time.Second}
	defer client.CloseIdleConnections()
	get := func(file, token string, want int) {
		t.Helper()
		url := strings.TrimSuffix(str(access.access["url"]), "index.html") + file
		req, err := http.NewRequest("GET", url, nil)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("X-Nice-Preview", token)
		res, err := client.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer res.Body.Close()
		data, err := io.ReadAll(res.Body)
		if err != nil || res.StatusCode != want || want == 200 && string(data) != "committed\n" {
			t.Fatal(file, res.StatusCode, string(data), err)
		}
	}
	token := str(access.access["token"])
	get("index.html", "", 403)
	get("index.html", token, 200)
	get("credentials.json", token, 404)
	get("authdata.json", token, 404)
	get("%2e%2e/index.html", token, 404)
	mid := "msn_123456789abc"
	if err = s.exec(`INSERT INTO missions(mission_id,goal,repo_root,repo_common_dir,target_branch,base_commit_sha,status,stage_models_json,created_at,updated_at)
 VALUES(?,'goal',?,?,'main',?,'completed','{}',?,?)`, mid, s.repo, s.common, base, now(), now()); err != nil {
		t.Fatal(err)
	}
	snap := `{"workflow":{"delivery_mode":"confirm","nodes":[{"execution_mode":"modify_code"}]}}`
	if err = s.exec("INSERT INTO workflow_runs(mission_id,snapshot_json,snapshot_sha256,status,created_at,updated_at) VALUES(?,?,?,'completed',?,?)", mid, snap, digest(snap), now(), now()); err != nil {
		t.Fatal(err)
	}
	for key, sha := range map[string]string{"a": base, "b": head} {
		if err = s.exec(`INSERT INTO workflow_candidates(candidate_id,mission_id,node_id,branch_name,worktree_path,target_base_commit_sha,worktree_start_commit_sha,candidate_head_sha,diff_sha256,status,contributing_providers_json,created_at,updated_at)
     VALUES(?,?,?,'nice/new','test',?,?,?,'diff','active','["codex"]',?,?)`, key, mid, key, base, base, sha, now(), now()); err != nil {
			t.Fatal(err)
		}
	}
	source := Obj{"candidate_id": "b", "candidate_head_sha": head}
	params := Obj{"mission_id": mid, "owner_generation": 1, "request": "更新网页", "iteration": Obj{"source": source, "policies": Obj{}}}
	proposal, err := s.previewIteration(ctx, params)
	if err != nil || len(str(proposal["token"])) != 64 || proposal["target_sha"] != base {
		t.Fatal(proposal, err)
	}
	source["candidate_head_sha"] = base
	if _, err = s.previewIteration(ctx, params); errorCode(err) != "ITERATION_SOURCE_STALE" {
		t.Fatal("stale source", err)
	}
	diff, err := s.versionChanges(ctx, Obj{"left": Obj{"mission_id": mid, "candidate_id": "a", "candidate_head_sha": base}, "right": Obj{"mission_id": mid, "candidate_id": "b", "candidate_head_sha": head}})
	if err != nil || len(arr(diff["changes"])) != 3 {
		t.Fatal(diff, err)
	}
	if err = s.exec("UPDATE missions SET goal=?", "网页步骤：点击 #ok；检查 #status 包含「完成」"); err != nil {
		t.Fatal(err)
	}
	var imageBody bytes.Buffer
	if err = jpeg.Encode(&imageBody, image.NewRGBA(image.Rect(0, 0, 2, 2)), nil); err != nil {
		t.Fatal(err)
	}
	encoded := base64.StdEncoding.EncodeToString(imageBody.Bytes())
	s.checks = map[string]chan Obj{}
	s.out = webFixtureWriter(func(frame Obj) {
		payload := obj(frame["payload"])
		if frame["event"] != "web_check" || len(arr(payload["steps"])) != 2 {
			t.Fatal(frame)
		}
		rows := []Obj{}
		for i, step := range arr(payload["steps"]) {
			rows = append(rows, Obj{"index": i + 1, "action": obj(step)["action"], "target": obj(step)["target"], "status": "passed", "expected": "点击完成", "actual": "已完成"})
		}
		for _, key := range []string{"stale", str(payload["request"])} {
			if _, e := s.webRPC(ctx, "web_check_result", Obj{"request": key, "status": "passed", "steps": rows, "image": encoded, "beforeImage": encoded}); e != nil {
				t.Fatal(e)
			}
		}
	})
	candidate, err := s.candidateRow(mid, "b")
	if err != nil {
		t.Fatal(err)
	}
	report, err := s.webCheck(ctx, mid, candidate)
	if err != nil || report["status"] != "passed" || report["step_count"] != 2 || report["image_sha256"] == nil || len(s.checks) != 0 {
		t.Fatal(report, err)
	}
	if err = s.exec("INSERT INTO workflow_web_checks VALUES('b',?,?,?)", head, digest("[]"), jsonText(report)); err != nil {
		t.Fatal(err)
	}
	for _, before := range []bool{true, false} {
		r, err := s.webRPC(ctx, "web_screenshot", Obj{"mission_id": mid, "candidate_id": "b", "candidate_head_sha": head, "before": before})
		if err != nil || r["image"] != encoded {
			t.Fatal("missing screenshot", err)
		}
	}
	if _, err = s.webRPC(ctx, "web_screenshot", Obj{"mission_id": mid, "candidate_id": "b", "candidate_head_sha": base}); errorCode(err) != "STALE_VERSION" {
		t.Fatal("stale screenshot exposed", err)
	}
}
