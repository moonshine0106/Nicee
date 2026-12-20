package worker

import "nice.studio/mygo/internal/attachment"

func prepareLiveAttachments(req, payload object) error {
	raw, supplied := req["attachments"]
	if !supplied {
		return nil
	}
	files, _ := raw.([]any)
	parsed, err := attachment.Parse(files)
	if err != nil {
		return &bridgeError{"INVALID_ATTACHMENT", err.Error()}
	}
	if len(parsed) > 0 {
		clean := make([]object, len(parsed))
		for i, file := range parsed {
			clean[i] = object{"name": file.Name, "mime": file.MIME, "data": file.Encoded}
		}
		payload["attachments"] = clean
	}
	return nil
}
