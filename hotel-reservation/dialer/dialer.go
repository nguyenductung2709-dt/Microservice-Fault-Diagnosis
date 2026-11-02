package dialer

import (
	"fmt"
	"time"

	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability"
	"github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/tls"
	consul "github.com/hashicorp/consul/api"
	"go.opentelemetry.io/otel/trace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/keepalive"
)

// DialOption allows optional config for dialer
type DialOption func(name string) (grpc.DialOption, error)

// WithTracerProvider traces RPC calls with native OpenTelemetry
func WithTracerProvider(provider trace.TracerProvider) DialOption {
	return func(name string) (grpc.DialOption, error) {
		return observability.GRPCClientOption(provider), nil
	}
}

// WithBalancer enables client side load balancing
func WithBalancer(registry *consul.Client) DialOption {
	return func(name string) (grpc.DialOption, error) {
		return grpc.WithDefaultServiceConfig(`{"loadBalancingConfig": [{"round_robin":{}}]}`), nil
	}
}

// Dial returns a load balanced grpc client conn with tracing interceptor
func Dial(name string, opts ...DialOption) (*grpc.ClientConn, error) {

	dialopts := []grpc.DialOption{
		grpc.WithKeepaliveParams(keepalive.ClientParameters{
			// Servers use gRPC's default five-minute minimum. An omitted Time
			// is clamped to ten seconds by WithKeepaliveParams and violates it.
			Time:                5 * time.Minute,
			Timeout:             120 * time.Second,
			PermitWithoutStream: false,
		}),
	}
	if tlsopt := tls.GetDialOpt(); tlsopt != nil {
		dialopts = append(dialopts, tlsopt)
	} else {
		dialopts = append(dialopts, grpc.WithTransportCredentials(insecure.NewCredentials()))
	}

	for _, fn := range opts {
		opt, err := fn(name)
		if err != nil {
			return nil, fmt.Errorf("config error: %v", err)
		}
		dialopts = append(dialopts, opt)
	}

	// Dial retains the existing passthrough resolver and eager connection
	// behavior; switching to NewClient would change the public Dial contract.
	conn, err := grpc.Dial(name, dialopts...) //nolint:staticcheck // Preserve legacy resolver and connection behavior.
	if err != nil {
		return nil, fmt.Errorf("failed to dial %s: %v", name, err)
	}

	return conn, nil
}
