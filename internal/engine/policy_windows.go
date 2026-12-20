package engine

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"
	"unicode"
	"unicode/utf8"
	"unsafe"

	"nice.studio/mygo/internal/approval"
	"nice.studio/mygo/internal/approvaldb"
	"nice.studio/mygo/internal/storedb"
)

func policyDTO(p Obj, branch string) Obj {
	if p == nil {
		return nil
	}
	row := maps.Clone(p)
	viewArrays(row, "allowed_write_globs", "allowed_command_prefixes", "frozen_gate_commands")
	viewBools(row, "signed_by_human", "allow_network", "auto_merge_local")
	reason := "OK"
	expiry, err := time.Parse(time.RFC3339Nano, str(p["expires_at"]))
	switch {
	case row["signed_by_human"] != true:
		reason = "POLICY_NOT_HUMAN_SIGNED"
	case row["allow_network"] == true:
		reason = "POLICY_NETWORK_FORBIDDEN"
	case row["auto_merge_local"] == true:
		reason = "POLICY_TERMS_NOT_ALLOWED"
	case p["revoked_at"] != nil:
		reason = "POLICY_REVOKED"
	case err != nil || !time.Now().Before(expiry):
		reason = "POLICY_EXPIRED"
	case p["target_branch"] != branch:
		reason = "POLICY_TARGET_BRANCH_MISMATCH"
	case str(p["policy_version_sha256"]) == "" || approval.PolicyVersion(p) != p["policy_version_sha256"] || !approval.ValidGates(str(p["frozen_gate_commands_json"]), str(p["frozen_gate_commands_sha256"])):
		reason = "POLICY_VERSION_TAMPERED"
	default:
		for _, g := range viewArray(row["frozen_gate_commands"]) {
			for _, arg := range viewArray(obj(g)["argv"]) {
				if strings.EqualFold(filepath.Base(str(arg)), "mygo_merge.py") {
					reason = "POLICY_GATE_COMMANDS_MISMATCH"
				}
			}
		}
	}
	row["currently_valid"] = reason == "OK"
	row["validity_reason"] = reason
	return row
}

func (s *Server) activePolicy() (Obj, error) {
	row, err := s.one("SELECT * FROM project_policies WHERE repo_common_dir_sha256=? AND revoked_at IS NULL ORDER BY signed_at DESC,rowid DESC LIMIT 1", digest(s.common))
	if err != nil {
		return nil, err
	}
	if policyDTO(row, s.branch)["currently_valid"] != true {
		return nil, nil
	}
	// Keep the raw, verified columns for scope checks. The UI copy omits JSON fields.
	return row, nil
}

func (s *Server) verifyPolicy(mid string) error {
	_, err := s.verifiedPolicy(mid)
	return err
}

func (s *Server) verifiedPolicy(mid string) (Obj, error) {
	run, err := s.one(`SELECT w.snapshot_json,w.gate_commands_sha256,w.gate_commands_json,m.target_branch,m.repo_root,m.repo_common_dir
 FROM workflow_runs w JOIN missions m USING(mission_id) WHERE w.mission_id=?`, mid)
	if err != nil {
		return nil, err
	}
	snap := decode(str(run["snapshot_json"]))
	if snap == nil || !viewSame(str(run["repo_root"]), s.repo) || !viewSame(str(run["repo_common_dir"]), s.common) {
		return nil, fail("INVALID_WORKFLOW_SNAPSHOT", "无法核对任务所属项目。")
	}
	if str(snap["project_policy_id"]) == "" && str(snap["project_policy_version_sha256"]) == "" && snap["project_policy_auto_merge_local"] != true {
		return nil, nil
	}
	policy, err := s.activePolicy()
	if err != nil {
		return nil, err
	}
	if policy == nil || policy["policy_id"] != snap["project_policy_id"] || policy["policy_version_sha256"] != snap["project_policy_version_sha256"] ||
		run["target_branch"] != s.branch || policy["frozen_gate_commands_sha256"] != run["gate_commands_sha256"] || snap["project_policy_auto_merge_local"] == true ||
		!approval.ValidGates(str(run["gate_commands_json"]), str(run["gate_commands_sha256"])) {
		return nil, fail("PROJECT_POLICY_INACTIVE", "任务授权已过期、被撤销或与当前验收设置不一致。")
	}
	return policy, nil
}

func (s *Server) projectPolicy(ctx context.Context, method string, p Obj) (Obj, error) {
	switch method {
	case "get_project_policy":
		branch, err := s.git(ctx, s.repo, "symbolic-ref", "--quiet", "--short", "HEAD")
		if err != nil {
			branch = ""
		}
		rows, err := s.rows("SELECT * FROM project_policies WHERE repo_common_dir_sha256=? ORDER BY signed_at DESC,rowid DESC LIMIT 20", digest(s.common))
		if err != nil {
			return nil, err
		}
		var active Obj
		for i, row := range rows {
			rows[i] = policyDTO(row, branch)
			if i == 0 && rows[i]["currently_valid"] == true && branch == s.branch {
				active = rows[i]
			}
		}
		return Obj{"policy": active, "policies": viewEmpty(rows), "target_branch": branch}, nil
	case "revoke_project_policy":
		key := str(p["policy_id"])
		reason := viewClip(viewText(strings.TrimSpace(str(p["reason"])), "HUMAN_REVOKED"), 2000)
		revoked := false
		err := s.tx(func(db *storedb.DB) error {
			at := now()
			row, e := db.Execute("UPDATE project_policies SET revoked_at=?,revoke_reason=? WHERE policy_id=? AND repo_common_dir_sha256=? AND revoked_at IS NULL", at, reason, key, digest(s.common))
			if e != nil || row.RowCount == 0 {
				return e
			}
			revoked = true
			return approvaldb.RevokePolicy(db, key, reason, at)
		})
		if err != nil {
			return nil, err
		}
		row, err := s.one("SELECT * FROM project_policies WHERE policy_id=? AND repo_common_dir_sha256=?", key, digest(s.common))
		if err != nil {
			return nil, err
		}
		if row == nil {
			return nil, fail("POLICY_NOT_FOUND", "项目中找不到待撤销的授权。")
		}
		return Obj{"revoked": revoked, "policy": policyDTO(row, s.branch)}, nil
	case "sign_project_policy":
		if s.mock {
			return nil, fail("NATIVE_CONFIRMATION_REQUIRED", "模拟模式无法签署项目授权。")
		}
		row, err := s.policyTerms(p)
		if err != nil {
			return nil, err
		}
		before, err := s.policyBranch(ctx)
		if err != nil {
			return nil, err
		}
		view := policyDTO(row, s.branch)
		if view["currently_valid"] != true {
			return nil, fail("INVALID_PROJECT_POLICY", "项目授权条款、路径或有效期无效。")
		}
		begin := time.Now()
		if !policyConsent(s.repo, view) {
			return nil, fail("NATIVE_CONFIRMATION_REQUIRED", "未确认项目授权。")
		}
		after, err := s.policyBranch(ctx)
		if err != nil || before != after || ctx.Err() != nil || time.Since(begin) > 6*time.Minute {
			return nil, fail("POLICY_CONFIRMATION_STALE", "签署期间项目或授权条件已变化。")
		}
		if err = s.savePolicy(row); err != nil {
			return nil, err
		}
		// The terms are local and immutable. Expiry can still pass during commit.
		if expires, _ := time.Parse(time.RFC3339Nano, str(row["expires_at"])); !time.Now().Before(expires) {
			view["currently_valid"], view["validity_reason"] = false, "POLICY_EXPIRED"
		}
		return Obj{"policy": view}, nil
	}
	return nil, fail("UNKNOWN_METHOD", method)
}

func (s *Server) policyBranch(ctx context.Context) (string, error) {
	branch, err := s.git(ctx, s.repo, "symbolic-ref", "--quiet", "--short", "HEAD")
	if err != nil || branch != s.branch {
		return "", fail("POLICY_BRANCH_CHANGED", "当前检出的分支已变化。")
	}
	return s.git(ctx, s.repo, "rev-parse", "--verify", "HEAD^{commit}")
}
func (s *Server) savePolicy(row Obj) error {
	return s.tx(func(db *storedb.DB) error {
		repoHash := digest(s.common)
		if policyDTO(row, s.branch)["currently_valid"] != true || row["repo_common_dir_sha256"] != repoHash {
			return fail("POLICY_CONFIRMATION_STALE", "授权条款已失效。")
		}
		at := now()
		old, err := db.Execute("SELECT policy_id FROM project_policies WHERE repo_common_dir_sha256=? AND revoked_at IS NULL", repoHash)
		if err != nil {
			return err
		}
		if _, err = db.Execute("UPDATE project_policies SET revoked_at=?,revoke_reason='SUPERSEDED_BY_NEW_POLICY' WHERE repo_common_dir_sha256=? AND revoked_at IS NULL", at, repoHash); err != nil {
			return err
		}
		for _, prev := range old.Rows {
			if err = approvaldb.RevokePolicy(db, str(prev[0]), "SUPERSEDED_BY_NEW_POLICY", at); err != nil {
				return err
			}
		}
		_, err = db.Execute(`INSERT INTO project_policies(policy_id,repo_common_dir_sha256,policy_version_sha256,target_branch,
      allowed_write_globs_json,allowed_command_prefixes_json,frozen_gate_commands_json,frozen_gate_commands_sha256,
      max_calls_per_mission,max_concurrency,allow_network,auto_merge_local,signed_by_human,signed_at,expires_at)
      VALUES(:policy_id,:repo_common_dir_sha256,:policy_version_sha256,:target_branch,:allowed_write_globs_json,:allowed_command_prefixes_json,
      :frozen_gate_commands_json,:frozen_gate_commands_sha256,:max_calls_per_mission,:max_concurrency,0,0,1,:signed_at,:expires_at)`, storedb.Named(row))
		return err
	})
}

var policyBadHead = regexp.MustCompile(`(?i)^(sh|bash|zsh|dash|fish|cmd|powershell|pwsh|curl|wget|irm|invoke-webrequest|invoke-restmethod|ssh|scp|sftp|nc|ncat|rm|del|rmdir|remove-item|format|diskpart|shutdown|reg|sudo|su|chmod|chown)(\.exe)?$`)

func (s *Server) policyTerms(p Obj) (Obj, error) {
	invalid := fail("INVALID_PROJECT_POLICY", "项目授权条款、路径或有效期无效。")
	for _, k := range []string{"allow_network", "auto_merge_local"} {
		if b, exists := p[k]; exists && b != false {
			return nil, fail("POLICY_TERMS_NOT_ALLOWED", "项目授权禁止联网和自动合并。")
		}
	}
	if s.branch == "" || p["target_branch"] != s.branch {
		return nil, fail("POLICY_BRANCH_CHANGED", "目标分支不匹配。")
	}
	expiry, err := time.Parse(time.RFC3339Nano, str(p["expires_at"]))
	if err != nil || !expiry.After(time.Now()) {
		return nil, invalid
	}
	patterns := arr(p["allowed_write_globs"])
	if len(patterns) < 1 || len(patterns) > 32 {
		return nil, invalid
	}
	globs := []string{}
	seen := map[string]bool{}
	for _, raw := range patterns {
		pattern, ok := raw.(string)
		pattern = strings.ReplaceAll(strings.TrimSpace(pattern), "\\", "/")
		for strings.HasPrefix(pattern, "./") {
			pattern = pattern[2:]
		}
		if !ok || pattern == "" || strings.HasPrefix(pattern, "/") || strings.ContainsAny(pattern, "\r\n\x00:") || utf8.RuneCountInString(pattern) > 256 {
			return nil, invalid
		}
		parts := strings.FieldsFunc(pattern, func(r rune) bool { return r == '/' })
		for _, part := range parts {
			if part == "." || part == ".." {
				return nil, invalid
			}
		}
		norm := strings.Join(parts, "/")
		if !seen[norm] {
			seen[norm] = true
			globs = append(globs, norm)
		}
	}
	prefixes := arr(p["allowed_command_prefixes"])
	if prefixes == nil {
		if p["allowed_command_prefixes"] != nil {
			return nil, invalid
		}
		prefixes = []any{}
	}
	if len(prefixes) > 32 {
		return nil, invalid
	}
	for _, cmd := range prefixes {
		argv := arr(cmd)
		if len(argv) == 0 || len(argv) > 64 || policyBadHead.MatchString(filepath.Base(str(argv[0]))) {
			return nil, invalid
		}
		for _, raw := range argv {
			v, ok := raw.(string)
			if !ok || strings.TrimSpace(v) == "" || strings.ContainsAny(v, "\r\n\x00|;&<>\x60") || strings.Contains(v, "$(") {
				return nil, invalid
			}
		}
	}
	gates, sha, err := normalizeGates(p["gate_commands"])
	if err != nil {
		return nil, err
	}
	row := Obj{"policy_id": id("pol_"), "repo_common_dir_sha256": digest(s.common), "target_branch": s.branch,
		"allowed_write_globs_json": approval.CanonicalJSON(globs), "allowed_command_prefixes_json": approval.CanonicalJSON(prefixes),
		"frozen_gate_commands_json": approval.CanonicalJSON(gates), "frozen_gate_commands_sha256": sha,
		"allow_network": false, "auto_merge_local": false, "signed_by_human": true, "signed_at": now(),
		"expires_at": expiry.UTC().Format(time.RFC3339Nano), "revoked_at": nil, "revoke_reason": ""}
	for k, limit := range map[string]int{"max_calls_per_mission": 64, "max_concurrency": 4} {
		n := num(p[k])
		if p[k] == nil {
			n = map[string]int{"max_calls_per_mission": 16, "max_concurrency": 2}[k]
		}
		if n < 1 || n > limit {
			return nil, invalid
		}
		row[k] = n
	}
	row["policy_version_sha256"] = approval.PolicyVersion(row)
	return row, nil
}

// Only the OS dialog can supply consent. No renderer-provided flag is accepted.
func policyConsent(repo string, policy Obj) bool {
	body, err := json.MarshalIndent(Obj{"workspace": repo, "policy": policy}, "", "  ")
	if err != nil || utf8.RuneCount(body) > 3800 || strings.ContainsFunc(string(body), func(r rune) bool { return unicode.In(r, unicode.Cf, unicode.Zl, unicode.Zp) }) {
		return false
	}
	message, err := syscall.UTF16PtrFromString(fmt.Sprintf("仅授权以下项目中列出的文件写入。命令仍须确认，禁止联网和自动合并。是否签署？\n\n%s", body))
	if err != nil {
		return false
	}
	title, _ := syscall.UTF16PtrFromString("Nice 项目授权")
	proc := syscall.NewLazyDLL("user32.dll").NewProc("MessageBoxW")
	if proc.Find() != nil {
		return false
	}
	result, _, _ := proc.Call(0, uintptr(unsafe.Pointer(message)), uintptr(unsafe.Pointer(title)), 0x00000134)
	return result == 6
}
