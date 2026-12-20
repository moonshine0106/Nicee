package worker

import "testing"

func TestMergeConfirmationUsesFreshTrustedSnapshot(t *testing.T) {
	request := object{"mission_id": "msn_000000000001", "candidate_id": "cand_000000000001", "owner_generation": float64(2)}
	snapshot := object{}
	for key, value := range request {
		snapshot[key] = value
	}
	for _, key := range mergeSnapshotKeys {
		request[key], snapshot[key] = key, key
	}
	request["human_confirmed_native_dialog"] = true
	candidate := object{
		"ready_to_merge": true, "pending_merge_confirmation": snapshot,
		"candidate_head_sha": snapshot["reviewed_candidate_sha"],
	}
	payload := object{"mission_id": request["mission_id"], "candidate_id": request["candidate_id"], "owner_generation": request["owner_generation"]}
	confirmed, err := mergeConfirmationPayload(request, candidate, payload)
	if err != nil || confirmed == nil || confirmed["human_confirmed_native_dialog"] != nil {
		t.Fatalf("trusted snapshot was not projected cleanly: %v, %v", confirmed, err)
	}
	for _, key := range append([]string{"owner_generation", "candidate_id", "mission_id"}, mergeSnapshotKeys[:]...) {
		value := request[key]
		request[key] = "stale"
		if _, err := mergeConfirmationPayload(request, candidate, payload); err == nil {
			t.Errorf("accepted changed %s", key)
		}
		request[key] = value
	}
	snapshot["diff_truncated"] = true
	if _, err := mergeConfirmationPayload(request, candidate, payload); err == nil {
		t.Fatal("accepted partial review")
	}
}
