package worker

import (
	"maps"
	"testing"
)

func TestMergeConfirmationUsesFreshTrustedSnapshot(t *testing.T) {
	request := desktopRequest(t, "confirmWorkflowCandidateMerge")
	snapshot := maps.Clone(request)
	delete(snapshot, "mission_handle")
	request["human_confirmed_native_dialog"] = true
	candidate := object{
		"ready_to_merge": true, "pending_merge_confirmation": snapshot,
		"candidate_head_sha": snapshot["reviewed_candidate_sha"],
	}
	payload := object{"mission_id": request["mission_id"], "candidate_id": request["candidate_id"], "owner_generation": request["owner_generation"]}
	confirmed, err := mergeConfirmationPayload(request, candidate, payload)
	if err != nil || !maps.Equal(confirmed, snapshot) {
		t.Fatalf("trusted snapshot was not projected cleanly: %v, %v", confirmed, err)
	}
	for key := range snapshot {
		value := request[key]
		request[key] = "stale"
		if _, err := mergeConfirmationPayload(request, candidate, payload); err == nil {
			t.Errorf("accepted changed %s", key)
		}
		delete(request, key)
		if _, err := mergeConfirmationPayload(request, candidate, payload); err == nil {
			t.Errorf("accepted missing %s", key)
		}
		request[key] = value
	}
	snapshot["diff_truncated"] = true
	if _, err := mergeConfirmationPayload(request, candidate, payload); err == nil {
		t.Fatal("accepted partial review")
	}
}
