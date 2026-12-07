package httpapi

import (
	"bytes"
	"embed"
	"encoding/json"
	"net/http"
	"strconv"
	"strings"
)

// The route inventory originated in P0/D0; ValidationError documents the native
// loc/msg contract. Historical oracle documents remain separate and immutable.
//
//go:embed contract-docs/*
var contractDocumentation embed.FS

func (h *Handler) serveDocumentation(w http.ResponseWriter, r *http.Request) {
	file := map[string]string{"/openapi.json": "openapi.json", "/docs": "docs.html",
		"/docs/oauth2-redirect": "oauth2.html", "/redoc": "redoc.html"}[r.URL.Path]
	content, err := contractDocumentation.ReadFile("contract-docs/" + file)
	if err != nil {
		h.failure(w, err)
		return
	}
	contentType := "text/html; charset=utf-8"
	if file == "openapi.json" {
		contentType = "application/json"
	}
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Content-Length", strconv.Itoa(len(content)))
	w.WriteHeader(200)
	w.Write(content)
}

// chatGPTOperations is the intake-scope subset published for a ChatGPT GPT Action. Its
// operationIds are stable: saved GPT configurations call operations by these names.
// GPT Actions cap descriptions at 300 characters and cannot send custom headers.
var chatGPTOperations = []struct{ path, method, id, description string }{
	{"/v1/repositories", "get", "listRepositories",
		"List repositories registered with Phalanx. Use a repository's id as repository_id when creating an item."},
	{"/v1/items", "post", "createItem",
		"File a new Phalanx work item for a registered repository. goal states the work; target defaults to checked_in (merged). Returns the item, including its id and current execution."},
	{"/v1/items/{item_id}", "get", "getItem",
		"Read a work item and its current execution, including its id, status, stage and version."},
	{"/v1/owner/inbox", "get", "getOwnerInbox",
		"List executions waiting for an owner answer, with each question, its item and execution ids and the version to pass as expected_version."},
	{"/v1/items/{item_id}/executions/{execution_id}/reply", "post", "replyToItem",
		"Answer the question a waiting execution asked. expected_version must be the execution's current version from getOwnerInbox or getItem."},
}

// serveChatGPTOpenAPI publishes the intake-scope subset of openapi.json for a GPT Action,
// with operationIds, descriptions and this server's origin.
func (h *Handler) serveChatGPTOpenAPI(w http.ResponseWriter, r *http.Request, q *requestState) {
	content, err := contractDocumentation.ReadFile("contract-docs/openapi.json")
	if err != nil {
		h.failure(w, err)
		return
	}
	var full struct {
		OpenAPI    string                               `json:"openapi"`
		Info       map[string]any                       `json:"info"`
		Paths      map[string]map[string]map[string]any `json:"paths"`
		Components struct {
			Schemas map[string]any `json:"schemas"`
		} `json:"components"`
	}
	decoder := json.NewDecoder(bytes.NewReader(content))
	decoder.UseNumber()
	if err := decoder.Decode(&full); err != nil {
		h.failure(w, err)
		return
	}
	paths, schemas := map[string]any{}, map[string]any{}
	var collect func(any)
	collect = func(value any) {
		switch value := value.(type) {
		case map[string]any:
			if ref, ok := value["$ref"].(string); ok {
				name := strings.TrimPrefix(ref, "#/components/schemas/")
				if _, seen := schemas[name]; !seen {
					schemas[name] = full.Components.Schemas[name]
					collect(full.Components.Schemas[name])
				}
			}
			for _, entry := range value {
				collect(entry)
			}
		case []any:
			for _, entry := range value {
				collect(entry)
			}
		}
	}
	for _, spec := range chatGPTOperations {
		operation := map[string]any{}
		for key, value := range full.Paths[spec.path][spec.method] {
			operation[key] = value
		}
		delete(operation, "security")
		operation["operationId"], operation["description"] = spec.id, spec.description
		var parameters []any
		for _, parameter := range asList(operation["parameters"]) {
			if entry, ok := parameter.(map[string]any); ok && entry["in"] != "header" {
				parameters = append(parameters, parameter)
			}
		}
		if parameters == nil {
			delete(operation, "parameters")
		} else {
			operation["parameters"] = parameters
		}
		collect(operation)
		methods, _ := paths[spec.path].(map[string]any)
		if methods == nil {
			methods = map[string]any{}
			paths[spec.path] = methods
		}
		methods[spec.method] = operation
	}
	origin := h.Google.publicOrigin()
	if origin == "" {
		origin = scheme(r) + "://" + r.Host
	}
	writeJSON(w, 200, map[string]any{
		"openapi": full.OpenAPI,
		"info": map[string]any{"title": "Phalanx intake", "version": full.Info["version"],
			"description": "File, read and answer Phalanx work items. Sign in with Google; only allowlisted accounts are accepted."},
		"servers":    []any{map[string]any{"url": origin}},
		"paths":      paths,
		"components": map[string]any{"schemas": schemas},
	})
}

func asList(value any) []any {
	list, _ := value.([]any)
	return list
}
