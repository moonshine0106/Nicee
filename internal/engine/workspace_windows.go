package engine

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"

	"nice.studio/mygo/internal/candidate"
	"nice.studio/mygo/internal/gitexec"
	"nice.studio/mygo/internal/gitmerge"
	"nice.studio/mygo/internal/records"
	"nice.studio/mygo/internal/storedb"
	"nice.studio/mygo/internal/worktree"
)

var commitID = regexp.MustCompile("^(?:[0-9a-f]{40}|[0-9a-f]{64})$")

func localDir(dir string) bool {
	root, e := filepath.EvalSymlinks(dir)
	return e == nil && filepath.IsAbs(dir) && strings.EqualFold(filepath.Clean(dir), root) && !strings.HasPrefix(root, "\\\\")
}
func fileHashes(names ...string) (string, error) {
	items := []string{}
	for _, name := range names {
		f, e := os.Open(name)
		if os.IsNotExist(e) {
			items = append(items, "MISSING")
			continue
		}
		if e != nil {
			return "", e
		}
		h := sha256.New()
		_, e = io.Copy(h, f)
		f.Close()
		if e != nil {
			return "", e
		}
		items = append(items, fmt.Sprintf("%x", h.Sum(nil)))
	}
	return digest(strings.Join(items, "|")), nil
}
func runGit(g *gitexec.Runner, args ...string) (string, error) {
	r, e := g.Run(args...)
	if e != nil {
		return "", e
	}
	if r.Code != 0 {
		text := strings.TrimSpace(string(r.Stderr))
		if len(text) > 1000 {
			text = text[:1000]
		}
		return "", fail("GIT_FAILED", fmt.Sprintf("git %s 失败。%s", args[0], text))
	}
	return strings.TrimRight(string(r.Stdout), "\r\n"), nil
}
func (s *Server) runner(ctx context.Context, dir string) (*gitexec.Runner, error) {
	if !localDir(dir) {
		return nil, fail("WORKSPACE_UNSAFE", "工作树路径不存在或经过重定向。")
	}
	g := &gitexec.Runner{Dir: dir, Home: s.home, Git: s.gitExe, Context: ctx, Timeout: 45 * time.Second}
	gitDir := s.common
	if !strings.EqualFold(dir, s.repo) {
		if !strings.EqualFold(filepath.Dir(dir), s.treeRoot()) {
			return nil, fail("WORKSPACE_UNSAFE", "该工作树不属于当前项目。")
		}
		marker, e := os.ReadFile(filepath.Join(dir, ".git"))
		if e != nil {
			return nil, e
		}
		gitDir = filepath.Clean(strings.TrimSpace(strings.TrimPrefix(string(marker), "gitdir: ")))
		if !strings.EqualFold(filepath.Dir(gitDir), filepath.Join(s.common, "worktrees")) || !localDir(gitDir) {
			return nil, fail("WORKSPACE_UNSAFE", "工作树元数据已变化。")
		}
		if _, e = os.Stat(filepath.Join(gitDir, "config.worktree")); !os.IsNotExist(e) {
			return nil, fail("WORKSPACE_UNSAFE", "不允许单独覆盖工作树配置。")
		}
	}
	config, e := fileHashes(filepath.Join(s.common, "config"), filepath.Join(gitDir, "config.worktree"), filepath.Join(s.home, "empty_gitconfig"))
	if e != nil || config != s.frozenConfig {
		return nil, fail("GIT_CONFIG_CHANGED", "仓库配置已改变，请重新打开项目。")
	}
	attrs, e := fileHashes(filepath.Join(s.common, "info", "attributes"), filepath.Join(gitDir, "info", "attributes"), filepath.Join(s.home, "empty_gitattributes"))
	if e != nil {
		return nil, e
	}
	g.Frozen = &gitexec.Frozen{GitDir: gitDir, Common: s.common, Config: config, Attributes: attrs}
	return g, nil
}
func (s *Server) git(ctx context.Context, dir string, args ...string) (string, error) {
	g, e := s.runner(ctx, dir)
	if e != nil {
		return "", e
	}
	if len(args) == 0 {
		return "", errors.New("missing Git operation")
	}
	s.count("git." + args[0])
	return runGit(g, args...)
}
func (s *Server) operation(ctx context.Context, dir, op string, p Obj) (Obj, error) {
	g, e := s.runner(ctx, dir)
	if e != nil {
		return nil, e
	}
	b, e := json.Marshal(p)
	if e != nil {
		return nil, e
	}
	var v any
	switch strings.SplitN(op, ".", 2)[0] {
	case "worktree":
		v, e = worktree.Handle(g, op, b)
	case "candidate":
		v, e = candidate.Handle(g, op, b)
	case "merge":
		v, e = gitmerge.Handle(g, op, b)
	default:
		return nil, errors.New("unknown Git operation")
	}
	if e != nil {
		return nil, e
	}
	result := decode(jsonText(v))
	if r := str(result["rejected"]); r != "" {
		return nil, fail("GIT_PRECONDITION", r)
	}
	s.count(op)
	return result, nil
}
func (s *Server) treeRoot() string { return filepath.Join(filepath.Dir(s.dbPath), "worktrees") }

func openProject(path string) (db *storedb.DB, err error) {
	dir := filepath.Dir(path)
	if err = os.MkdirAll(dir, 0700); err != nil {
		return
	}
	if !localDir(dir) {
		return nil, fail("DATABASE_PATH", "数据库目录不允许重定向。")
	}
	for _, suffix := range []string{"", "-wal", "-shm", "-journal"} {
		f, e := os.Lstat(path + suffix)
		if e != nil && !os.IsNotExist(e) {
			return nil, e
		}
		if e == nil && !f.Mode().IsRegular() {
			return nil, fail("DATABASE_PATH", "数据库路径无效。")
		}
	}
	d, e := storedb.Open(path, 5000)
	if e != nil {
		return nil, e
	}
	defer func() {
		if err != nil {
			d.Close()
		}
	}()
	v, e := d.Execute("PRAGMA user_version")
	if e != nil {
		return nil, e
	}
	if n := num(v.Rows[0][0]); n != 0 && n != 12 {
		return nil, fail("DATABASE_VERSION", "请先使用兼容的 Nice 版本迁移此数据库。")
	}
	for _, q := range []string{"PRAGMA trusted_schema=OFF", "PRAGMA foreign_keys=ON", "PRAGMA journal_mode=WAL", "PRAGMA synchronous=NORMAL", "BEGIN IMMEDIATE"} {
		if _, e = d.Execute(q); e != nil {
			return nil, e
		}
	}
	defer func() {
		if d.InTransaction() {
			d.Execute("ROLLBACK")
		}
	}()
	if _, e = records.Handle(d, "records.schema", nil); e != nil {
		return nil, e
	}
	if _, e = d.Execute("PRAGMA user_version=12"); e != nil {
		return nil, e
	}
	if _, e = d.Execute("COMMIT"); e != nil {
		return nil, e
	}
	return d, nil
}
func (s *Server) bind(ctx context.Context, p Obj) (Obj, error) {
	repo := filepath.Clean(str(p["repo_path"]))
	handle := str(p["workspace_handle"])
	if !localDir(repo) || handle == "" {
		return nil, fail("WORKSPACE_UNSAFE", "请打开本地项目根目录。")
	}
	exe, e := exec.LookPath("git.exe")
	if e != nil {
		return nil, e
	}
	home := filepath.Join(s.stateDir, "git-home")
	if e = os.MkdirAll(home, 0700); e != nil || !localDir(home) {
		return nil, fail("WORKSPACE_UNSAFE", "Git 配置目录不可用。")
	}
	for _, name := range []string{"empty_gitconfig", "empty_gitattributes"} {
		if info, err := os.Lstat(filepath.Join(home, name)); err == nil && (!info.Mode().IsRegular() || info.Size() != 0) {
			return nil, fail("GIT_CONFIG_CHANGED", "Git 隔离配置已被修改。")
		}
	}
	g := &gitexec.Runner{Dir: repo, Home: home, Git: exe, Context: ctx}
	if p["create_project"] == true || s.mock {
		if _, err := worktree.Handle(g, "worktree.init", []byte("{}")); err != nil {
			return nil, err
		}
	}
	top, e := runGit(g, "rev-parse", "--show-toplevel")
	if e != nil || !strings.EqualFold(filepath.Clean(top), repo) {
		return nil, fail("GIT_ROOT_REQUIRED", "请选择有提交记录的 Git 项目根目录。")
	}
	common, e := runGit(g, "rev-parse", "--path-format=absolute", "--git-common-dir")
	if e != nil {
		return nil, e
	}
	common = filepath.Clean(common)
	if !strings.EqualFold(common, filepath.Join(repo, ".git")) || !localDir(common) {
		return nil, fail("WORKSPACE_UNSAFE", "请选择项目主工作区。")
	}
	frozen, e := fileHashes(filepath.Join(common, "config"), filepath.Join(common, "config.worktree"), filepath.Join(home, "empty_gitconfig"))
	if e != nil {
		return nil, e
	}
	if _, e = os.Stat(filepath.Join(common, "config.worktree")); !os.IsNotExist(e) {
		return nil, fail("GIT_CONFIG_UNSAFE", "不支持独立工作树配置。")
	}
	keys, e := runGit(g, "config", "--local", "--no-includes", "--name-only", "--list")
	if e != nil {
		return nil, e
	}
	for _, key := range strings.Fields(strings.ToLower(keys)) {
		for _, prefix := range []string{"include.", "includeif.", "filter.", "diff.", "merge.", "core.hookspath", "core.fsmonitor", "core.worktree", "core.alternaterefscommand", "core.sshcommand", "core.attributesfile", "extensions.worktreeconfig", "credential.helper", "gpg.", "submodule.", "protocol.", "core.editor", "core.pager", "core.gitproxy"} {
			if strings.HasPrefix(key, prefix) {
				return nil, fail("GIT_CONFIG_UNSAFE", "项目包含未获许可的 Git 配置 "+key)
			}
		}
	}
	g.Frozen = &gitexec.Frozen{Common: common, GitDir: common, Config: frozen}
	g.Frozen.Attributes, e = fileHashes(filepath.Join(common, "info", "attributes"), filepath.Join(common, "info", "attributes"), filepath.Join(home, "empty_gitattributes"))
	if e != nil {
		return nil, e
	}
	branch, e := runGit(g, "symbolic-ref", "--short", "HEAD")
	if e != nil {
		return nil, e
	}
	head, e := runGit(g, "rev-parse", "--verify", "HEAD")
	if e != nil || !commitID.MatchString(head) {
		return nil, fail("MISSING_HEAD", "请先为项目创建一次提交。")
	}
	dirty, e := runGit(g, "status", "--porcelain=v1", "--untracked-files=normal")
	if e != nil {
		return nil, e
	}
	key := digest(common)
	path := filepath.Join(s.stateDir, key[:24], "nice.db")
	db, e := openProject(path)
	if e != nil {
		return nil, e
	}
	if s.db != nil {
		s.db.Close()
	}
	s.repo, s.common, s.handle, s.branch, s.dbPath, s.db, s.gitExe, s.home, s.frozenConfig = repo, common, handle, branch, path, db, exe, home, frozen
	if err := s.reconcileMerge(ctx); err != nil {
		return nil, err
	}
	s.webMu.Lock()
	for k, closePreview := range s.previews {
		closePreview()
		delete(s.previews, k)
	}
	s.webMu.Unlock()
	warnings := []string{}
	if dirty != "" {
		warnings = append(warnings, "主工作区有未提交的改动，合并前请先处理。")
	}
	return Obj{"repo_root": repo, "repo_label": filepath.Base(repo), "workspace_handle": handle, "repo_common_dir": common, "repo_common_dir_sha256": key, "repo_id": key[:16], "db_path": path, "target_branch": branch, "head_sha": head, "working_tree_clean": dirty == "", "models_catalog": []any{}, "providers_status": []any{}, "discovery_pending": true, "git_isolation_ok": true, "gate_environment": Obj{"platform": "win32", "available": true}, "warnings": warnings, "missions_schema_ready": true}, nil
}

func (s *Server) nodeDir(ctx context.Context, mid, nid string, attempt int, write bool, base string) (string, func(), error) {
	noop := func() {}
	m, e := s.one("SELECT * FROM missions WHERE mission_id=?", mid)
	if e != nil {
		return "", noop, e
	}
	if base == "" {
		base = str(m["base_commit_sha"])
	}
	if str(m["repo_root"]) != s.repo || !commitID.MatchString(base) {
		return "", noop, fail("WORKSPACE_MISMATCH", "工作树起点无效。")
	}
	root := s.treeRoot()
	if e = os.MkdirAll(root, 0700); e != nil || !localDir(root) {
		return "", noop, fail("WORKSPACE_UNSAFE", "隔离目录不可用。")
	}
	slug := id("wt_")
	s.gitMu.Lock()
	wt, e := s.operation(ctx, s.repo, "worktree.add", Obj{"root": root, "sha": base, "slug": slug, "detached": !write, "protected": []string{s.branch}})
	s.gitMu.Unlock()
	if e != nil {
		return "", noop, e
	}
	dir := str(wt["path"])
	if write {
		r, e := s.one("SELECT status,worktree_path FROM workflow_node_runs WHERE mission_id=? AND node_id=? AND attempt_no=?", mid, nid, attempt)
		if e != nil || r == nil {
			return "", noop, fail("STALE_NODE_ATTEMPT", "写入节点已变化。")
		}
		e = s.exec("UPDATE workflow_node_runs SET worktree_path=?,candidate_branch=?,target_base_commit_sha=?,worktree_start_commit_sha=? WHERE mission_id=? AND node_id=? AND attempt_no=?", dir, wt["branch"], m["base_commit_sha"], base, mid, nid, attempt)
		return dir, noop, e
	}
	return dir, func() {
		s.gitMu.Lock()
		defer s.gitMu.Unlock()
		_, _ = s.operation(context.Background(), s.repo, "worktree.remove", Obj{"root": root, "path": dir, "detached": true, "sha": base, "status": "completed"})
	}, nil
}
