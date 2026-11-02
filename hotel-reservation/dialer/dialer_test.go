package dialer

import (
	"context"
	"net"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"golang.org/x/net/http2"
	"google.golang.org/grpc"
	health "google.golang.org/grpc/health/grpc_health_v1"
	"google.golang.org/grpc/keepalive"
)

// Observe the real plaintext HTTP/2 frames without consuming or changing them.
// Counting only non-ACK PING frames excludes responses to server/BDP probes.
type observedListener struct {
	net.Listener
	connections atomic.Int64
	pings       atomic.Int64
}

func (l *observedListener) Accept() (net.Conn, error) {
	conn, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	l.connections.Add(1)
	return &observedConnection{Conn: conn, pings: &l.pings}, nil
}

type observedConnection struct {
	net.Conn
	pings       *atomic.Int64
	pending     []byte
	prefaceRead bool
}

func (c *observedConnection) Read(buffer []byte) (int, error) {
	n, err := c.Conn.Read(buffer)
	c.pending = append(c.pending, buffer[:n]...)
	if !c.prefaceRead {
		if len(c.pending) < len(http2.ClientPreface) {
			return n, err
		}
		c.pending = c.pending[len(http2.ClientPreface):]
		c.prefaceRead = true
	}
	for len(c.pending) >= 9 {
		length := int(c.pending[0])<<16 | int(c.pending[1])<<8 | int(c.pending[2])
		if len(c.pending) < 9+length {
			break
		}
		if http2.FrameType(c.pending[3]) == http2.FramePing && c.pending[4]&byte(http2.FlagPingAck) == 0 {
			c.pings.Add(1)
		}
		c.pending = c.pending[9+length:]
	}
	return n, err
}

type waitingHealthServer struct {
	health.UnimplementedHealthServer
	started chan struct{}
	release chan struct{}
}

func (s *waitingHealthServer) Check(ctx context.Context, req *health.HealthCheckRequest) (*health.HealthCheckResponse, error) {
	if req.Service == "hold" {
		close(s.started)
		select {
		case <-s.release:
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	return &health.HealthCheckResponse{Status: health.HealthCheckResponse_SERVING}, nil
}

func TestKeepaliveDoesNotPingEveryTenSeconds(t *testing.T) {
	for _, activeRPC := range []bool{false, true} {
		name := "idle"
		if activeRPC {
			name = "waiting RPC"
		}
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			observed := &observedListener{Listener: listener}
			service := &waitingHealthServer{started: make(chan struct{}), release: make(chan struct{})}
			var release sync.Once
			defer release.Do(func() { close(service.release) })
			// Mirror the deployed servers: allow idle pings, with the default five-minute minimum.
			server := grpc.NewServer(grpc.KeepaliveEnforcementPolicy(keepalive.EnforcementPolicy{PermitWithoutStream: true}))
			health.RegisterHealthServer(server, service)
			served := make(chan struct{})
			go func() {
				defer close(served)
				if err := server.Serve(observed); err != nil && err != grpc.ErrServerStopped {
					t.Errorf("serve gRPC: %v", err)
				}
			}()
			defer func() { server.Stop(); <-served }()
			// Disable bandwidth-estimation probes so every observed non-ACK PING
			// comes from keepalive. This leaves the production keepalive options intact.
			conn, err := Dial(listener.Addr().String(), func(string) (grpc.DialOption, error) {
				return grpc.WithStaticConnWindowSize(65535), nil
			})
			if err != nil {
				t.Fatal(err)
			}
			defer func() {
				if err := conn.Close(); err != nil {
					t.Error(err)
				}
			}()
			client := health.NewHealthClient(conn)
			ctx, cancel := context.WithTimeout(context.Background(), 25*time.Second)
			defer cancel()
			if _, err := client.Check(ctx, &health.HealthCheckRequest{}); err != nil {
				t.Fatal(err)
			}
			completed := make(chan error, 1)
			if activeRPC {
				go func() { _, err := client.Check(ctx, &health.HealthCheckRequest{Service: "hold"}); completed <- err }()
				select {
				case <-service.started:
				case <-ctx.Done():
					t.Fatal("waiting RPC did not start")
				}
			}
			before := observed.pings.Load()
			// The broken configuration emits its first keepalive at ten seconds. Allow
			// extra time for scheduling before inspecting the actual wire traffic.
			timer := time.NewTimer(15 * time.Second)
			defer timer.Stop()
			select {
			case <-timer.C:
			case <-ctx.Done():
				t.Fatal(ctx.Err())
			}
			if got := observed.pings.Load() - before; got != 0 {
				t.Errorf("sent %d premature HTTP/2 keepalive PINGs", got)
			}
			release.Do(func() { close(service.release) })
			if activeRPC {
				select {
				case err := <-completed:
					if err != nil {
						t.Fatal(err)
					}
				case <-ctx.Done():
					t.Fatal(ctx.Err())
				}
			}
			if _, err := client.Check(ctx, &health.HealthCheckRequest{}); err != nil {
				t.Fatal(err)
			}
			if got := observed.connections.Load(); got != 1 {
				t.Fatalf("connection was replaced: accepted %d TCP connections", got)
			}
		})
	}
}
