FROM golang:1.25.1 AS builder

WORKDIR /workspace

COPY go.sum go.sum
COPY go.mod go.mod
COPY vendor/ vendor/

COPY cmd/ cmd/
COPY dialer/ dialer/
COPY faultpolicy/ faultpolicy/
COPY registry/ registry/
COPY services/ services/
COPY tls/ tls/
COPY observability/ observability/
COPY tune/ tune/

COPY config.json config.json

ARG APP_VERSION=dev

RUN CGO_ENABLED=0 GOOS=linux GO111MODULE=on go install -ldflags="-s -w -X github.com/delimitrou/DeathStarBench/tree/master/hotelReservation/observability.Version=${APP_VERSION}" -mod=vendor ./cmd/...

