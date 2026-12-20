package worker

import (
	"encoding/json"
	"fmt"
	"testing"
)

func TestSpeechPageUsesOneScopedRequest(t *testing.T) {
	const mid = "msn_123456abcdef"
	calls := 0
	c := liveTestClient(t, func(rpc testRPC) object {
		if rpc.Method != "get_model_speech" || rpc.Params["mission_id"] != mid || rpc.Params["workspace_handle"] != "ws" || rpc.Params["owner_generation"] != float64(3) || rpc.Params["cursor"] != fmt.Sprint(calls*32) {
			t.Errorf("unexpected speech request %s: %v", rpc.Method, rpc.Params)
		}
		calls++
		return object{"cursor": fmt.Sprint(min(calls*32, 321)), "has_more": calls < 11, "chunks": []any{}}
	})
	c.live.handle = "ws"
	c.live.missions = map[string]struct{}{mid: {}}
	cursor := "0"
	for range 11 {
		result, err := c.Call("getModelSpeech", object{"args": []any{mid, cursor, float64(3)}})
		if err != nil || asObject(result)["ok"] != true {
			t.Fatalf("speech: %v %v", result, err)
		}
		cursor = asString(asObject(asObject(result)["page"])["cursor"])
	}
	for _, args := range [][]any{{mid, "0", 0.5}, {mid, "0", 0.0}, {mid, "0"}, {"unknown", "0", 3.0}} {
		result, err := c.Call("getModelSpeech", object{"args": args})
		if err != nil || asObject(result)["ok"] != false {
			t.Fatalf("bad scope accepted %v", args)
		}
	}
	if calls != 11 || cursor != "321" {
		t.Fatalf("page requests %d cursor %s", calls, cursor)
	}
}

func TestSpeechHintIsScopedAndLossy(t *testing.T) {
	const mid = "msn_123456abcdef"
	c := &Client{live: &liveSession{handle: "w", missions: map[string]struct{}{mid: {}}}, events: make(chan string, 2), emit: func(string) {}}
	hint := object{"workspace_handle": "old", "mission_handle": mid, "owner_generation": 1.0, "cursor": "321", "text": "private"}
	send := func() { c.forwardEvent(response{Event: "speech_available", Payload: hint}) }
	send()
	if len(c.events) != 0 {
		t.Fatal("forwarded old workspace")
	}
	hint["workspace_handle"] = "w"
	send()
	send()
	c.publish(object{"type": "approval_requested"})
	if len(c.events) != 2 {
		t.Fatal("no room left for approval")
	}
	var event object
	if err := json.Unmarshal([]byte(<-c.events), &event); err != nil || event["text"] != nil || event["cursor"] != "321" {
		t.Fatalf("hint: %v %v", event, err)
	}
	if err := json.Unmarshal([]byte(<-c.events), &event); err != nil || event["type"] != "approval_requested" {
		t.Fatal("lost approval")
	}
}
