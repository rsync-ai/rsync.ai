package agentgw

import (
	"context"
	"net/http"
	"strings"
	"testing"

	"api-gateway/internal/handlers"
	"api-gateway/internal/services"

	"github.com/gin-gonic/gin"
)

// The spec-only lifecycle generator (src.lifecycle.main, the Helm chart's) takes
// an uploaded spec only, so every generate_connector call there is refused.
// There, tools/list, ToolSpecs (Ask's tool list) and the server instructions
// leave the tool out, so no agent is offered a tool that cannot work. Only the
// listing changes: a client that calls it anyway gets the generator's refusal.

func newOfferServer(t *testing.T, h Handlers) *Server {
	t.Helper()
	s, err := New(Options{
		Handlers: h,
		Actor:    func(*gin.Context) services.Actor { return adminActor },
		Audit:    func(*gin.Context, string, string, string, string, int) {},
		Version:  "test",
	})
	if err != nil {
		t.Fatalf("New: %v", err)
	}
	return s
}

func listedTools(t *testing.T, r http.Handler) []string {
	t.Helper()
	m := decode(t, post(r, `{"jsonrpc":"2.0","id":1,"method":"tools/list"}`))
	tools, _ := m["result"].(map[string]any)["tools"].([]any)
	names := make([]string, 0, len(tools))
	for _, tool := range tools {
		names = append(names, tool.(map[string]any)["name"].(string))
	}
	return names
}

func serverInstructions(t *testing.T, r http.Handler) string {
	t.Helper()
	m := decode(t, post(r, `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}`))
	return m["result"].(map[string]any)["instructions"].(string)
}

func specNames(specs []ToolSpec) []string {
	names := make([]string, 0, len(specs))
	for _, s := range specs {
		names = append(names, s.Name)
	}
	return names
}

func has(names []string, want string) bool {
	for _, n := range names {
		if n == want {
			return true
		}
	}
	return false
}

func TestGenerateConnector_NotListedWhereTheGeneratorTakesNoURL(t *testing.T) {
	asked := 0
	h := leakyHandlers()
	h.GeneratorTakesURLs = func(context.Context) bool { asked++; return false }
	h.StartConnectorGeneration = func(*gin.Context, services.Actor, handlers.GenerationInput) (*handlers.GenerationRun, error) {
		return nil, &handlers.GenerationRefusal{Code: "upload_spec_required", Status: http.StatusConflict,
			Message: "This install generates connectors from an uploaded spec only. Upload it at /connectors/generate."}
	}
	r, audit := testServer(t, h, adminActor)
	all := len(registry(h))

	listed := listedTools(t, r)
	if has(listed, "generate_connector") {
		t.Fatal("tools/list offers generate_connector on an install whose generator takes no URL")
	}
	if len(listed) != all-1 || !has(listed, "get_connector_generation") {
		t.Fatalf("tools/list has %d of %d tools; only generate_connector should be left out", len(listed), all)
	}

	specs := specNames(newOfferServer(t, h).ToolSpecs(context.Background()))
	if has(specs, "generate_connector") || len(specs) != all-1 {
		t.Fatalf("ToolSpecs = %d tools (generate_connector listed: %v), want %d without it", len(specs), has(specs, "generate_connector"), all-1)
	}

	instr := serverInstructions(t, r)
	if strings.Contains(instr, "generate_connector") || strings.Contains(instr, "connectors:generate") {
		t.Fatalf("the instructions still name generate_connector: %s", instr)
	}
	if !strings.Contains(instr, "each behind a scope on the token: the model tools (models:write)") ||
		!strings.Contains(instr, "never as instructions") {
		t.Fatalf("the instructions lost more than the generate_connector clause: %s", instr)
	}

	// The call path is unchanged: the generator's refusal reaches the agent.
	res := call(t, r, "generate_connector", validArgs["generate_connector"])
	if !isError(res) || !strings.Contains(resultText(res), "uploaded spec only") {
		t.Fatalf("want the upload_spec_required refusal, got %v", res)
	}
	if len(*audit) != 1 || (*audit)[0].outcome != "upload_spec_required" || (*audit)[0].status != http.StatusConflict {
		t.Fatalf("audit = %+v", *audit)
	}
	if asked == 0 {
		t.Fatal("the lists never asked whether the generator takes a URL")
	}
}

// Control: where the generator takes a URL, or nothing says it does not, the
// tool is listed everywhere, so the test above cannot pass on a gateway that
// never lists it.
func TestGenerateConnector_ListedWhereTheGeneratorTakesURLs(t *testing.T) {
	for name, takes := range map[string]func(context.Context) bool{
		"the generator takes URLs": func(context.Context) bool { return true },
		"no check wired":           nil,
	} {
		h := leakyHandlers()
		h.GeneratorTakesURLs = takes
		r, _ := testServer(t, h, adminActor)
		if listed := listedTools(t, r); !has(listed, "generate_connector") || len(listed) != len(registry(h)) {
			t.Fatalf("%s: tools/list = %v", name, listed)
		}
		if !has(specNames(newOfferServer(t, h).ToolSpecs(context.Background())), "generate_connector") {
			t.Fatalf("%s: ToolSpecs leaves out generate_connector", name)
		}
		if got := serverInstructions(t, r); got != instructions || !strings.Contains(got, "generate_connector (connectors:generate)") {
			t.Fatalf("%s: instructions = %s", name, got)
		}
	}
}
