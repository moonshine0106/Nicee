package engine

import (
	"fmt"
	"regexp"
	"strconv"
	"strings"
)

var (
	webTheme         = regexp.MustCompile(`夜间模式|暗色模式|亮色模式|深色模式|浅色模式|主题切换|切换.{0,6}主题|明暗切换|(?:dark|light|night) (?:theme|mode)|theme (?:toggle|switch)|(?:toggle|switch) (?:the )?theme`)
	webPersist       = regexp.MustCompile(`记住|记忆|保存|持久化|刷新.{0,16}(?:保持|保留|恢复|记|仍|不变|不丢|还在)|remember|persist|survive.{0,8}reload`)
	webSpeed         = regexp.MustCompile(`调速|变速|倍速|(?:调|改变|控制|滑块|拖动|快慢).{0,10}速度|速度.{0,8}(?:调|滑|控制|改变)|speed (?:control|slider|range)|(?:change|adjust|control|vary).{0,12}speed`)
	webAnimation     = regexp.MustCompile(`动画|动效|骑行|骑自行车|animate|animation`)
	webVisual        = regexp.MustCompile(`画|绘制|游戏|骑自行车|\bgame\b|canvas|draw`)
	webPlayback      = regexp.MustCompile(`暂停|开始播放|播放按钮|停止播放|\bpause\b|\bplay button\b`)
	webResume        = regexp.MustCompile(`继续(?:播放|动画|运动|骑行)|恢复播放|暂停.{0,8}继续|\bresume\b`)
	webSaveSpeed     = regexp.MustCompile(`(?:速度|倍速|调速|speed)[^，]{0,32}(?:记住|保存|记忆|持久化|刷新|persist|remember)|(?:记住|保存|记忆|持久化|刷新|persist|remember)[^，]{0,32}(?:速度|倍速|调速|speed)|速度，刷新.{0,8}(?:保持|保留|恢复|记|仍|不变|不丢)`)
	webSpeedTerm     = regexp.MustCompile(`速度|倍速|调速|speed`)
	webReset         = regexp.MustCompile(`重置|恢复初始|reset\b`)
	webScroll        = regexp.MustCompile(`阅读位置|滚动位置|阅读进度|scroll position`)
	webChapter       = regexp.MustCompile(`章节|章名|chapter`)
	webTodo          = regexp.MustCompile(`待办|todo\b|to-do\b`)
	webAdd           = regexp.MustCompile(`添加|新增|输入|新建|add\b`)
	webEnter         = regexp.MustCompile(`回车|enter\b`)
	webDone          = regexp.MustCompile(`勾选|标记.{0,3}完成|完成状态|check(?:ed)?\b|complete`)
	webStepHeader    = regexp.MustCompile(`(?m)^[ \t]*网页步骤[：:][ \t]*([^\r\n]*)`)
	webStepSeparator = regexp.MustCompile(`[；;]`)
	webClick         = regexp.MustCompile(`^点击\s*(#[A-Za-z][A-Za-z0-9_-]{0,79})$`)
	webText          = regexp.MustCompile(`^(在|检查)\s*(#[A-Za-z][A-Za-z0-9_-]{0,79})\s*(输入|包含)\s*「([^「」\r\n]{1,80})」$`)
	webKey           = regexp.MustCompile(`^在\s*(#[A-Za-z][A-Za-z0-9_-]{0,79})\s*按\s*(Enter|Space|Tab|Escape|Arrow(?:Up|Down|Left|Right)|Home|End|PageUp|PageDown)$`)
	webRange         = regexp.MustCompile(`^将\s*(#[A-Za-z][A-Za-z0-9_-]{0,79})\s*调到\s*(\d{1,5})$`)
	webClauses       = regexp.MustCompile(`[。！？!?\n；;，,]`)
	webNo            = regexp.MustCompile(`不要|无需|不必|不需要|不用|禁止|移除|删除|去掉|取消|废弃|do not|don't |without `)
)

func webExplicit(text string) ([]Obj, error) {
	matches := webStepHeader.FindAllStringSubmatch(text, -1)
	if len(matches) == 0 {
		return nil, nil
	}
	invalid := fail("WEB_STEPS_INVALID", "网页步骤必须可以完整解析，最多 24 步，并以检查结果结束。")
	if len(matches) != 1 {
		return nil, invalid
	}
	steps := []Obj{}
	for _, item := range webStepSeparator.Split(strings.TrimRight(strings.TrimSpace(matches[0][1]), "；;。"), -1) {
		item = strings.TrimSpace(item)
		var row Obj
		if item == "刷新" {
			row = Obj{"action": "reload"}
		} else if m := webClick.FindStringSubmatch(item); m != nil {
			row = Obj{"action": "click", "target": m[1]}
		} else if m := webKey.FindStringSubmatch(item); m != nil {
			row = Obj{"action": "key", "target": m[1], "key": m[2]}
		} else if m := webRange.FindStringSubmatch(item); m != nil {
			value, _ := strconv.Atoi(m[2])
			row = Obj{"action": "range", "target": m[1], "value": value}
		} else if m := webText.FindStringSubmatch(item); m != nil {
			if m[1] == "在" && m[3] == "输入" {
				row = Obj{"action": "input", "target": m[2], "value": m[4]}
			}
			if m[1] == "检查" && m[3] == "包含" {
				row = Obj{"action": "assert", "target": m[2], "property": "text", "comparison": "contains", "expected": m[4]}
			}
		}
		if row == nil || len(steps) == 24 {
			return nil, invalid
		}
		steps = append(steps, row)
	}
	if len(steps) == 0 || steps[len(steps)-1]["action"] != "assert" {
		return nil, invalid
	}
	return steps, nil
}

// Only built-in probes and the explicit, bounded step grammar may be executed.
func webPlan(text, raw string) (Obj, []Obj, error) {
	active := []string{}
	for _, clause := range webClauses.Split(strings.ToLower(text), -1) {
		if !webNo.MatchString(clause) {
			active = append(active, clause)
		}
	}
	goal := strings.Join(active, "，")
	theme := webTheme.MatchString(goal)
	persist := webPersist.MatchString(goal)
	speed := webSpeed.MatchString(goal)
	goals := Obj{"theme": theme, "persistTheme": theme && persist, "speed": speed,
		"animation": webAnimation.MatchString(goal), "visual": webVisual.MatchString(goal),
		"playback": webPlayback.MatchString(goal), "resume": webResume.MatchString(goal)}
	if steps, err := webExplicit(raw); err != nil || steps != nil {
		return goals, steps, err
	}
	var steps []Obj
	add := func(action, target string, opts Obj) {
		r := Obj{"action": action}
		if target != "" {
			r["target"] = target
		}
		for k, v := range opts {
			r[k] = v
		}
		steps = append(steps, r)
	}
	capture := func(target, prop, slot string) { add("capture", target, Obj{"property": prop, "slot": slot}) }
	compare := func(target, prop, slot, comparison string) {
		add("assert", target, Obj{"property": prop, "slot": slot, "comparison": comparison})
	}
	saveSpeed := webSaveSpeed.MatchString(goal)
	reset := (speed || webSpeedTerm.MatchString(goal)) && webReset.MatchString(goal)
	if saveSpeed || reset {
		capture("@speed", "value", "initial")
		add("key", "@speed", Obj{"key": "End"})
		compare("@speed", "value", "initial", "different")
		if saveSpeed {
			capture("@speed", "value", "chosen")
			add("reload", "", nil)
			compare("@speed", "value", "chosen", "same")
		}
		if reset {
			add("click", "@reset", nil)
			compare("@speed", "value", "initial", "same")
			if saveSpeed {
				add("reload", "", nil)
				compare("@speed", "value", "initial", "same")
			}
		}
	}
	if theme && webScroll.MatchString(goal) {
		chapter := webChapter.MatchString(goal)
		if chapter {
			capture("@chapter", "text", "chapter")
		}
		add("key", "@reading", Obj{"key": "PageDown"})
		add("assert", "@reading", Obj{"property": "scrollTop", "comparison": "atLeast", "expected": 1})
		capture("@reading", "scrollTop", "position")
		add("click", "@theme", nil)
		compare("@reading", "scrollTop", "position", "same")
		if chapter {
			add("key", "@reading", Obj{"key": "Home"})
			compare("@chapter", "text", "chapter", "same")
		}
	}
	if webTodo.MatchString(goal) && webAdd.MatchString(goal) {
		marker := "Nice 验收 42"
		add("input", "@todoInput", Obj{"value": marker})
		if webEnter.MatchString(goal) {
			add("key", "@todoInput", Obj{"key": "Enter"})
		} else {
			add("click", "@todoAdd", nil)
		}
		check := Obj{"property": "text", "comparison": "contains", "expected": marker}
		add("assert", "@todoItem", check)
		done := webDone.MatchString(goal)
		if done {
			add("click", "@todoDone", nil)
			add("assert", "@todoDone", Obj{"property": "checked", "expected": true})
		}
		if persist {
			add("reload", "", nil)
			add("assert", "@todoItem", check)
			if done {
				add("assert", "@todoDone", Obj{"property": "checked", "expected": true})
			}
		}
	}
	if len(steps) > 24 {
		return nil, nil, fail("WEB_STEPS_INVALID", "网页验收超过 24 步。")
	}
	return goals, steps, nil
}

func webReport(entry string, plan []Obj, result Obj) Obj {
	status := str(result["status"])
	if status != "passed" && status != "failed" {
		status = "unknown"
	}
	report := Obj{"entry": entry, "method": "loopback"}
	problems := []string{}
	for _, key := range []string{"errors", "verified", "unverified"} {
		fields := []string{}
		for _, raw := range arr(result[key]) {
			if text, ok := raw.(string); ok {
				fields = append(fields, viewClip(viewScrub(text), 300))
			}
			if len(fields) == 10 {
				break
			}
		}
		report[key] = fields
		if key == "errors" {
			problems = fields
		}
	}
	interactions := []Obj{}
	for _, raw := range arr(result["interactions"]) {
		item := obj(raw)
		switch item["kind"] {
		case "range", "speed", "playback", "theme", "persistTheme":
		default:
			continue
		}
		row := Obj{"kind": item["kind"], "status": item["status"]}
		for _, key := range []string{"label", "action", "before", "after", "detail"} {
			row[key] = viewClip(viewScrub(str(item[key])), 300)
		}
		if row["status"] == "failed" {
			status = "failed"
			problems = append(problems, viewText(row["detail"], "交互检查未通过。"))
		}
		if row["action"] == "" || row["before"] == "" || row["after"] == "" || row["status"] != "passed" && row["status"] != "failed" {
			row["status"] = "unverified"
		}
		interactions = append(interactions, row)
		if len(interactions) >= 8 {
			break
		}
	}
	report["interactions"] = interactions
	if len(plan) > 0 {
		got := arr(result["steps"])
		steps := []Obj{}
		for i, want := range plan {
			var row Obj
			if i < len(got) {
				row = obj(got[i])
			}
			expected, ok1 := row["expected"].(string)
			actual, ok2 := row["actual"].(string)
			state := str(row["status"])
			if num(row["index"]) != i+1 || row["action"] != want["action"] || str(row["target"]) != str(want["target"]) || !ok1 || !ok2 || strings.TrimSpace(expected) == "" || strings.TrimSpace(actual) == "" || state != "passed" && state != "failed" && state != "unverified" {
				state = "unverified"
				expected = "取得该步骤的观测"
				actual = "缺少匹配的浏览器记录"
			}
			steps = append(steps, Obj{"index": i + 1, "action": want["action"], "target": str(want["target"]), "status": state, "expected": viewClip(viewScrub(expected), 200), "actual": viewClip(viewScrub(actual), 200)})
			if state != "passed" {
				status = "failed"
				problems = append(problems, fmt.Sprintf("网页验收第 %d 步未通过。", i+1))
				break
			}
		}
		if len(got) != len(plan) && status == "passed" {
			status = "unknown"
			problems = append(problems, "网页验收记录数不一致。")
		}
		report["steps"] = steps
		report["step_count"] = len(plan)
	}
	if len(problems) > 0 && status == "passed" {
		status = "failed"
	}
	report["status"] = status
	report["errors"] = problems
	return report
}
