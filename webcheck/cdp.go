package webcheck

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sync"
	"time"

	"golang.org/x/net/websocket"
)

type cdpMessage struct {
	ID      uint64          `json:"id,omitempty"`
	Session string          `json:"sessionId,omitempty"`
	Method  string          `json:"method,omitempty"`
	Params  json.RawMessage `json:"params,omitempty"`
	Result  json.RawMessage `json:"result,omitempty"`
	Error   *struct {
		Message string `json:"message"`
	} `json:"error,omitempty"`
}

type cdpClient struct {
	wire    *websocket.Conn
	done    chan struct{}
	mutex   sync.Mutex
	write   sync.Mutex
	nextID  uint64
	pending map[uint64]chan cdpMessage
	onEvent func(cdpMessage)
}

func connectCDP(addr string, onEvent func(cdpMessage)) (*cdpClient, error) {
	config, err := websocket.NewConfig(addr, "http://127.0.0.1")
	if err != nil {
		return nil, err
	}
	config.Dialer = &netDialer
	wire, err := websocket.DialConfig(config)
	if err != nil {
		return nil, err
	}
	wire.MaxPayloadBytes = 32 << 20
	client := &cdpClient{wire: wire, done: make(chan struct{}), pending: make(map[uint64]chan cdpMessage), onEvent: onEvent}
	go client.read()
	return client, nil
}

func (client *cdpClient) read() {
	defer close(client.done)
	for {
		var message cdpMessage
		if websocket.JSON.Receive(client.wire, &message) != nil {
			return
		}
		if message.ID == 0 {
			client.onEvent(message)
			continue
		}
		client.mutex.Lock()
		if response := client.pending[message.ID]; response != nil {
			response <- message
		}
		client.mutex.Unlock()
	}
}

func (client *cdpClient) call(ctx context.Context, session, method string, params any, result any) error {
	data, err := json.Marshal(params)
	if err != nil {
		return err
	}
	response := make(chan cdpMessage, 1)
	client.mutex.Lock()
	client.nextID++
	id := client.nextID
	client.pending[id] = response
	client.mutex.Unlock()
	defer func() {
		client.mutex.Lock()
		delete(client.pending, id)
		client.mutex.Unlock()
	}()
	client.write.Lock()
	deadline := time.Now().Add(2 * time.Second)
	if end, ok := ctx.Deadline(); ok && end.Before(deadline) {
		deadline = end
	}
	_ = client.wire.SetWriteDeadline(deadline)
	err = websocket.JSON.Send(client.wire, cdpMessage{ID: id, Session: session, Method: method, Params: data})
	client.write.Unlock()
	if err != nil {
		return err
	}
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-client.done:
		return errors.New("网页验收浏览器已关闭")
	case message := <-response:
		if message.Error != nil {
			return fmt.Errorf("%s: %s", method, message.Error.Message)
		}
		if result != nil {
			return json.Unmarshal(message.Result, result)
		}
		return nil
	}
}
