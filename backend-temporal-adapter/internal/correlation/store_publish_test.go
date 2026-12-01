package correlation

import (
	"bufio"
	"context"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"testing"

	"github.com/go-redis/redis/v8"
)

// fakeRedis is just enough of a RESP server for WriteRequest: it records every
// command and answers SET with OK and PUBLISH with a count, or an error when
// failPublish is set. Connections are in-memory pipes; nothing listens on a port.
type fakeRedis struct {
	mu          sync.Mutex
	cmds        [][]string
	failPublish bool
}

func (f *fakeRedis) client() *redis.Client {
	return redis.NewClient(&redis.Options{
		Dialer: func(ctx context.Context, network, addr string) (net.Conn, error) {
			c, s := net.Pipe()
			go f.serve(s)
			return c, nil
		},
	})
}

func (f *fakeRedis) serve(conn net.Conn) {
	defer conn.Close()
	rd := bufio.NewReader(conn)
	for {
		cmd, err := readCommand(rd)
		if err != nil {
			return
		}
		f.mu.Lock()
		f.cmds = append(f.cmds, cmd)
		fail := f.failPublish
		f.mu.Unlock()

		reply := "+OK\r\n"
		switch strings.ToUpper(cmd[0]) {
		case "PING":
			reply = "+PONG\r\n"
		case "PUBLISH":
			reply = ":1\r\n"
			if fail {
				reply = "-ERR publish refused\r\n"
			}
		}
		if _, err := conn.Write([]byte(reply)); err != nil {
			return
		}
	}
}

func readCommand(rd *bufio.Reader) ([]string, error) {
	line, err := rd.ReadString('\n')
	if err != nil {
		return nil, err
	}
	if !strings.HasPrefix(line, "*") {
		return nil, fmt.Errorf("want an array, got %q", line)
	}
	n, err := strconv.Atoi(strings.TrimSpace(line[1:]))
	if err != nil {
		return nil, err
	}
	out := make([]string, 0, n)
	for i := 0; i < n; i++ {
		hdr, err := rd.ReadString('\n')
		if err != nil {
			return nil, err
		}
		size, err := strconv.Atoi(strings.TrimSpace(hdr[1:]))
		if err != nil {
			return nil, err
		}
		buf := make([]byte, size+2)
		if _, err := ioReadFull(rd, buf); err != nil {
			return nil, err
		}
		out = append(out, string(buf[:size]))
	}
	return out, nil
}

func ioReadFull(rd *bufio.Reader, buf []byte) (int, error) {
	read := 0
	for read < len(buf) {
		n, err := rd.Read(buf[read:])
		read += n
		if err != nil {
			return read, err
		}
	}
	return read, nil
}

func (f *fakeRedis) commands(name string) [][]string {
	f.mu.Lock()
	defer f.mu.Unlock()
	var out [][]string
	for _, c := range f.cmds {
		if strings.EqualFold(c[0], name) {
			out = append(out, c)
		}
	}
	return out
}

// The orchestrator's workers no longer SCAN every 100ms; they wait for this
// publish and fall back to a slow poll (shared/go/correlation/wake.go). Without
// the publish every agent step would wait out that fallback.
func TestWriteRequestPublishesTheAgentTypeAfterTheSet(t *testing.T) {
	f := &fakeRedis{}
	s := &Store{redis: f.client()}
	defer s.redis.Close()

	err := s.WriteRequest(context.Background(), Request{CorrelationID: "corr-1", AgentType: "planner"})
	if err != nil {
		t.Fatalf("WriteRequest: %v", err)
	}

	pubs := f.commands("PUBLISH")
	if len(pubs) != 1 {
		t.Fatalf("PUBLISH commands: got %d, want 1 (all commands: %v)", len(pubs), f.cmds)
	}
	if got := pubs[0][1:]; got[0] != requestNotifyChannel || got[1] != "planner" {
		t.Fatalf("PUBLISH %v, want [%s planner]", got, requestNotifyChannel)
	}

	// The worker that wakes must find the key, so the SET comes first.
	f.mu.Lock()
	defer f.mu.Unlock()
	setAt, pubAt := -1, -1
	for i, c := range f.cmds {
		switch strings.ToUpper(c[0]) {
		case "SET":
			setAt = i
		case "PUBLISH":
			pubAt = i
		}
	}
	if setAt < 0 || pubAt < setAt {
		t.Fatalf("SET at %d, PUBLISH at %d: the request must be stored before the wake-up", setAt, pubAt)
	}
}

// The request is already stored when the publish runs, and the worker's fallback
// poll still finds it, so a failed publish must not fail the activity.
func TestWriteRequestSucceedsWhenThePublishFails(t *testing.T) {
	f := &fakeRedis{failPublish: true}
	s := &Store{redis: f.client()}
	defer s.redis.Close()

	if err := s.WriteRequest(context.Background(), Request{CorrelationID: "corr-2", AgentType: "executor"}); err != nil {
		t.Fatalf("WriteRequest returned %v after a failed PUBLISH; want nil", err)
	}
	if len(f.commands("SET")) != 1 {
		t.Fatalf("want the request SET once, got commands %v", f.cmds)
	}
}

// The adapter keeps its own copy of the channel name instead of importing
// shared/go/correlation; the two drifting apart would silently turn every
// wake-up into a fallback poll.
func TestRequestNotifyChannelMatchesTheWorkersSide(t *testing.T) {
	path := filepath.Join("..", "..", "..", "shared", "go", "correlation", "wake.go")
	src, err := os.ReadFile(path)
	if err != nil {
		t.Fatalf("read %s: %v", path, err)
	}
	m := regexp.MustCompile(`const RequestNotifyChannel = "([^"]+)"`).FindSubmatch(src)
	if m == nil {
		t.Fatalf("%s no longer declares RequestNotifyChannel as a string constant", path)
	}
	if string(m[1]) != requestNotifyChannel {
		t.Fatalf("workers subscribe to %q, the adapter publishes on %q", m[1], requestNotifyChannel)
	}
}
