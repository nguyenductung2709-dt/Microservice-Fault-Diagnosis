.DEFAULT_GOAL := help

include .bingo/Variables.mk

DOWNLOAD_DIR = /tmp
BIN_DIR = $(shell pwd)/bin

OS := $(shell uname -s | tr '[:upper:]' '[:lower:]' | sed 's/darwin/osx/')
ARCH := $(shell uname -m | sed 's/arm64/aarch_64/')

PROTOC_VERION = 25.0
PROTOC_PACKAGE = protoc-$(PROTOC_VERION)-$(OS)-$(ARCH)
PROTOC_BIN = $(BIN_DIR)/protoc

.PHONY: help
help: ## Display this help.
	@awk 'BEGIN {FS = ":.*##"; printf "\nUsage:\n  make \033[36m<target>\033[0m\n"} /^[a-zA-Z_0-9-]+:.*?##/ { printf "  \033[36m%-24s\033[0m %s\n", $$1, $$2 } /^##@/ { printf "\n\033[1m%s\033[0m\n", substr($$0, 5) } ' $(MAKEFILE_LIST)

.PHONY: proto
proto: protoc-plugins ## Generates proto buffer code
	for f in services/*/proto/*.proto; do \
		$(PROTOC_BIN) --go_out=. --go_opt=paths=source_relative \
			--go-grpc_out=. --go-grpc_opt=paths=source_relative \
			--plugin=protoc-gen-go=$(PROTOC_GEN_GO) \
			--plugin=protoc-gen-go-grpc=$(PROTOC_GEN_GO_GRPC) \
			$$f; \
	done

.PHONY: run
run: ## Builds and runs the application using Docker Compose
	docker compose build frontend
	docker compose up --no-build

.PHONY: bin
bin: ## Creates bin directory
	mkdir -p $(BIN_DIR)

.PHONY: clean 
clean: ## Removes all binaries in bin directory
	rm -rf $(BIN_DIR)

.PHONY: protoc
protoc: bin $(PROTOC_GEN_GO) ## Downloads protoc compiler
	curl -LSs https://github.com/protocolbuffers/protobuf/releases/download/v$(PROTOC_VERION)/$(PROTOC_PACKAGE).zip -o $(DOWNLOAD_DIR)/$(PROTOC_PACKAGE).zip
	unzip -qqo $(DOWNLOAD_DIR)/$(PROTOC_PACKAGE).zip -d $(DOWNLOAD_DIR)/$(PROTOC_PACKAGE)
	mv -f $(DOWNLOAD_DIR)/$(PROTOC_PACKAGE)/bin/protoc $(BIN_DIR)

.PHONY: protoc-plugins
protoc-plugins: protoc $(PROTOC_GEN_GO) $(PROTOC_GEN_GO_GRPC) ## Installs pinned protobuf plugins
