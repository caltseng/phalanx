# Refresh the public Linux/amd64 builder digest in a reviewed PR with acceptance.
FROM --platform=linux/amd64 golang:1.27.4-bookworm@sha256:ce59b41415e2524ae99926fe1f37ce48ba8c194dcbd2a56a65436cdcefa2bd34 AS build
ENV CGO_ENABLED=0 GOOS=linux GOARCH=amd64 GOTOOLCHAIN=local GOENV=off
WORKDIR /src/server
COPY server/go.mod server/go.sum ./
COPY server/third_party ./third_party
RUN go mod download && go mod verify
COPY server/cmd ./cmd
COPY server/internal ./internal
ARG REVISION=unversioned
RUN go build -trimpath -buildvcs=false -ldflags="-s -w -X main.revision=${REVISION}" -o /out/phalanx-server ./cmd/phalanx-server \
    && go build -trimpath -buildvcs=false -ldflags="-s -w -X main.revision=${REVISION}" -o /out/phalanx-postgres ./cmd/phalanx-postgres

FROM scratch AS migrator
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /out/phalanx-postgres /app/phalanx-postgres
USER 65532:65532
ENTRYPOINT ["/app/phalanx-postgres"]

FROM scratch AS api
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=build /out/phalanx-server /app/phalanx-server
COPY phalanx/static /app/assets
USER 65532:65532
ENV PHALANX_LISTEN_MODE=container PHALANX_STORAGE=postgres
EXPOSE 8080
ENTRYPOINT ["/app/phalanx-server"]
CMD ["--assets", "/app/assets"]
