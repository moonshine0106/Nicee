package worker

import (
	"bytes"
	"encoding/base64"
	"strings"
	"unicode/utf8"
)

const (
	attachmentMaxFiles       = 4
	attachmentMaxEncodedSize = 640000
	attachmentMaxBytes       = 480000
	attachmentMaxTextRunes   = 32000
)

func prepareLiveAttachments(req, payload object) error {
	raw, supplied := req["attachments"]
	if !supplied {
		return nil
	}
	files, valid := raw.([]any)
	if !valid || len(files) > attachmentMaxFiles {
		return &bridgeError{"INVALID_ATTACHMENT", "每次最多添加 4 个附件。"}
	}
	encodedSize, decodedSize, textSize := 0, 0, 0
	attachments := make([]object, 0, len(files))
	for _, item := range files {
		file := asObject(item)
		name, mime, data := asString(file["name"]), asString(file["mime"]), asString(file["data"])
		encodedSize += len(data)
		if name == "" || utf8.RuneCountInString(name) > 180 || strings.ContainsAny(name, "/\\\r\n\x00") {
			return &bridgeError{"INVALID_ATTACHMENT", "请使用有效的附件文件名。"}
		}
		if data == "" || encodedSize > attachmentMaxEncodedSize || strings.ContainsAny(data, "\r\n") {
			return &bridgeError{"INVALID_ATTACHMENT", "附件为空或总大小超过 480 KB。"}
		}
		content, err := base64.StdEncoding.Strict().DecodeString(data)
		decodedSize += len(content)
		if err != nil || len(content) == 0 || decodedSize > attachmentMaxBytes {
			return &bridgeError{"INVALID_ATTACHMENT", "附件编码无效或总大小超过 480 KB。"}
		}
		switch mime {
		case "text/plain":
			text := bytes.TrimPrefix(content, []byte{0xef, 0xbb, 0xbf})
			if !utf8.Valid(text) || bytes.IndexByte(text, 0) >= 0 || len(bytes.TrimSpace(text)) == 0 {
				return &bridgeError{"INVALID_ATTACHMENT", "文本附件需要包含可读的 UTF-8 内容。"}
			}
			textSize += utf8.RuneCount(text)
			if textSize > attachmentMaxTextRunes {
				return &bridgeError{"INVALID_ATTACHMENT", "文本附件合计最多 32000 字，请截取相关内容。"}
			}
		case "image/png":
			if !bytes.HasPrefix(content, []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'}) {
				return &bridgeError{"INVALID_ATTACHMENT", "请重新添加有效的 PNG 图片。"}
			}
		case "image/jpeg":
			if !bytes.HasPrefix(content, []byte{0xff, 0xd8, 0xff}) {
				return &bridgeError{"INVALID_ATTACHMENT", "请重新添加有效的 JPEG 图片。"}
			}
		default:
			return &bridgeError{"INVALID_ATTACHMENT", "请使用 PNG、JPEG 或 UTF-8 文本。"}
		}
		attachments = append(attachments, object{"name": name, "mime": mime, "data": data})
	}
	if len(attachments) > 0 {
		payload["attachments"] = attachments
	}
	return nil
}
