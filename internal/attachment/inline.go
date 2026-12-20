// Package attachment validates inline files at each trust boundary.
package attachment

import (
	"bytes"
	"encoding/base64"
	"errors"
	"strings"
	"unicode/utf8"
)

const (
	MaxFiles = 4
	MaxBytes = 480000
	// Base64 pads each file independently. Enforce the exact byte limit after decoding.
	MaxEncodedSize = (MaxBytes/3 + MaxFiles) * 4
	MaxTextRunes   = 32000
)

type File struct {
	Name, MIME, Encoded string
	Content             []byte
}

func Parse(files []any) ([]File, error) {
	if files == nil || len(files) > MaxFiles {
		return nil, errors.New("每次最多添加 4 个附件。")
	}
	encodedSize, decodedSize, textSize := 0, 0, 0
	attachments := make([]File, 0, len(files))
	for _, item := range files {
		file, _ := item.(map[string]any)
		name, _ := file["name"].(string)
		mime, _ := file["mime"].(string)
		data, _ := file["data"].(string)
		encodedSize += len(data)
		if name == "" || utf8.RuneCountInString(name) > 180 || strings.ContainsAny(name, "/\\\r\n\x00") {
			return nil, errors.New("请使用有效的附件文件名。")
		}
		if data == "" || encodedSize > MaxEncodedSize || strings.ContainsAny(data, "\r\n") {
			return nil, errors.New("附件为空或总大小超过 480 KB。")
		}
		content, err := base64.StdEncoding.Strict().DecodeString(data)
		decodedSize += len(content)
		if err != nil || len(content) == 0 || decodedSize > MaxBytes {
			return nil, errors.New("附件编码无效或总大小超过 480 KB。")
		}
		switch mime {
		case "text/plain":
			text := bytes.TrimPrefix(content, []byte{0xef, 0xbb, 0xbf})
			if !utf8.Valid(text) || bytes.IndexByte(text, 0) >= 0 || len(bytes.TrimSpace(text)) == 0 {
				return nil, errors.New("文本附件需要包含可读的 UTF-8 内容。")
			}
			textSize += utf8.RuneCount(text)
			if textSize > MaxTextRunes {
				return nil, errors.New("文本附件合计最多 32000 字，请截取相关内容。")
			}
		case "image/png":
			if !bytes.HasPrefix(content, []byte{0x89, 'P', 'N', 'G', '\r', '\n', 0x1a, '\n'}) {
				return nil, errors.New("请重新添加有效的 PNG 图片。")
			}
		case "image/jpeg":
			if !bytes.HasPrefix(content, []byte{0xff, 0xd8, 0xff}) {
				return nil, errors.New("请重新添加有效的 JPEG 图片。")
			}
		default:
			return nil, errors.New("请使用 PNG、JPEG 或 UTF-8 文本。")
		}
		attachments = append(attachments, File{name, mime, data, content})
	}
	return attachments, nil
}
