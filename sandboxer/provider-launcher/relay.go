package main

import (
	"bytes"
	"context"
	"errors"
	"io"
	"mime"
	"net"
	"net/http"
	"sync"
	"time"
)

const (
	responsesRoute       = "/v1/responses"
	chatCompletionsRoute = "/v1/chat/completions"
	messagesRoute        = "/v1/messages"
	requestLimit         = 1 << 20
	responseLimit        = 8 << 20
)

// Read and write deadlines are I/O inactivity deadlines, measured again
// before each socket operation. Active SSE has no elapsed-time limit.
type idleConn struct {
	net.Conn
	idle time.Duration
}

func (c idleConn) Read(p []byte) (int, error) {
	if err := c.SetReadDeadline(time.Now().Add(c.idle)); err != nil {
		return 0, err
	}
	return c.Conn.Read(p)
}

func (c idleConn) Write(p []byte) (int, error) {
	if err := c.SetWriteDeadline(time.Now().Add(c.idle)); err != nil {
		return 0, err
	}
	return c.Conn.Write(p)
}

type clientConnKey struct{}

type localPeer struct {
	net.Conn
	idle        time.Duration
	done        func()
	once        sync.Once
	readMu      sync.Mutex
	requestRead bool
}

func (c *localPeer) Read(p []byte) (int, error) {
	c.readMu.Lock()
	if c.requestRead {
		if err := c.SetReadDeadline(time.Now().Add(c.idle)); err != nil {
			c.readMu.Unlock()
			return 0, err
		}
	}
	c.readMu.Unlock()
	return c.Conn.Read(p)
}

func (c *localPeer) Write(p []byte) (int, error) {
	return idleConn{c.Conn, c.idle}.Write(p)
}

func (c *localPeer) finishRequestRead() {
	c.readMu.Lock()
	defer c.readMu.Unlock()
	c.requestRead = false
	// net/http uses a passive background read to detect a disconnect once
	// the body has arrived. That read must not time out an active SSE reply.
	_ = c.SetReadDeadline(time.Time{})
}

func (c *localPeer) Close() error {
	err := c.Conn.Close()
	c.once.Do(c.done)
	return err
}

type onePeerListener struct {
	net.Listener
	idle time.Duration
	mu   sync.Mutex
	busy bool
}

func (l *onePeerListener) Accept() (net.Conn, error) {
	for {
		conn, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		l.mu.Lock()
		if !l.busy {
			l.busy = true
			l.mu.Unlock()
			return &localPeer{
				Conn: conn, idle: l.idle, requestRead: true,
				done: func() {
					l.mu.Lock()
					l.busy = false
					l.mu.Unlock()
				},
			}, nil
		}
		l.mu.Unlock()
		_ = conn.Close()
	}
}

func providerHandler(idle time.Duration, route string) (http.Handler, func()) {
	transport := &http.Transport{
		DialContext: func(ctx context.Context, network, address string) (net.Conn, error) {
			if network != "tcp" || address != "localhost:80" {
				return nil, errors.New("unsupported managed provider destination")
			}
			conn, err := dialProvider(ctx, idle)
			if err != nil {
				return nil, err
			}
			return idleConn{conn, idle}, nil
		},
		DisableKeepAlives:      true,
		DisableCompression:     true,
		MaxResponseHeaderBytes: 8192,
	}
	client := &http.Client{
		Transport: transport,
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	return relay(client, route), transport.CloseIdleConnections
}

func relay(client *http.Client, route string) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer r.Body.Close()
		matchesRoute := r.RequestURI == route ||
			(route == messagesRoute && r.RequestURI == messagesRoute+"?beta=true")
		if r.Method != http.MethodPost || !matchesRoute || r.Host != listenAddress ||
			r.ProtoMajor != 1 || r.ProtoMinor != 1 {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		mediaType, _, mimeErr := mime.ParseMediaType(r.Header.Get("Content-Type"))
		if mimeErr != nil || mediaType != "application/json" ||
			r.Header.Get("Content-Encoding") != "" || len(r.TransferEncoding) != 0 ||
			r.ContentLength < 1 || r.ContentLength > requestLimit {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		body, err := io.ReadAll(io.LimitReader(r.Body, requestLimit+1))
		if err != nil || int64(len(body)) != r.ContentLength {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		if peer, ok := r.Context().Value(clientConnKey{}).(*localPeer); ok {
			peer.finishRequestRead()
		}
		// Rebuild the request. No client-supplied routing, auth, hop-by-hop
		// headers or destination enter the transport.
		upstream, err := http.NewRequestWithContext(
			r.Context(), http.MethodPost, "http://localhost"+route, bytes.NewReader(body),
		)
		if err != nil {
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		upstream.GetBody = nil // This request is not replayable.
		upstream.Header.Set("Content-Type", "application/json")
		upstream.Header.Set("Accept", "text/event-stream")
		response, err := client.Do(upstream)
		if err != nil {
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		defer response.Body.Close()
		switch response.StatusCode {
		case http.StatusConflict, http.StatusBadRequest:
			w.WriteHeader(response.StatusCode)
			return
		case http.StatusOK:
		default:
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		if response.Header.Get("Content-Type") != "text/event-stream" ||
			response.Header.Get("Content-Encoding") != "" {
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		stream(w, response.Body)
	})
}

func stream(w http.ResponseWriter, source io.Reader) {
	controller := http.NewResponseController(w)
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-store")
	remaining := responseLimit
	buffer := make([]byte, 16<<10)
	for {
		n, err := source.Read(buffer)
		if n > remaining {
			// Do not terminate a truncated SSE body as a successful HTTP
			// stream. Go suppresses logs for this intentional abort.
			panic(http.ErrAbortHandler)
		}
		if n > 0 {
			if _, writeErr := w.Write(buffer[:n]); writeErr != nil {
				panic(http.ErrAbortHandler)
			}
			if flushErr := controller.Flush(); flushErr != nil {
				panic(http.ErrAbortHandler)
			}
			remaining -= n
		}
		switch err {
		case nil:
		case io.EOF:
			return
		default:
			panic(http.ErrAbortHandler)
		}
	}
}
