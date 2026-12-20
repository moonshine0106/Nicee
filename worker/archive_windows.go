package worker

func (c *Client) legacyHistory(handle any) object {
	if c.live == nil {
		return fail(liveUnavailable("请先绑定项目，再查看旧版任务历史。"))
	}
	if err := c.requireWorkspace(handle); err != nil {
		return fail(err)
	}
	result, err := c.request("legacy_history", object{
		"repo_path": c.repo, "workspace_handle": c.live.handle,
	}, requestLimit)
	if err != nil {
		return fail(err)
	}
	missions, valid := result["missions"].([]any)
	more, validMore := result["has_more"].(bool)
	if !valid || !validMore || len(missions) > 100 {
		return fail(&bridgeError{"LEGACY_HISTORY_INVALID", "旧版历史响应格式不一致。"})
	}
	return object{"ok": true, "missions": missions, "has_more": more}
}
