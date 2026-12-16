// ARCHON depuis Go (bibliothèque standard seulement) : jeton, envoi en arrière-plan, suivi, webhooks.
//
//	go run exemples/integration/go/main.go http://127.0.0.1:8080 ark_... video.mp4 user-42-video.mp4
package main

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

type Archon struct {
	Server, Credential string // clé d'API (backend) ou jeton atk_... (application)
}

func (a Archon) do(method, path string, body io.Reader, headers map[string]string, out any) (int, error) {
	request, err := http.NewRequest(method, strings.TrimRight(a.Server, "/")+path, body)
	if err != nil {
		return 0, err
	}
	request.Header.Set("Authorization", "Bearer "+a.Credential)
	for key, value := range headers {
		request.Header.Set(key, value)
	}
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		return 0, err
	}
	defer response.Body.Close()
	data, _ := io.ReadAll(response.Body)
	if response.StatusCode >= 300 {
		return response.StatusCode, fmt.Errorf("%s %s: HTTP %d %s", method, path, response.StatusCode, data)
	}
	if out != nil {
		return response.StatusCode, json.Unmarshal(data, out)
	}
	return response.StatusCode, nil
}

// CreateToken (backend) : jeton limité aux fichiers user-ID-* de l'utilisateur.
func (a Archon) CreateToken(userID int, ttl int) (string, error) {
	body, _ := json.Marshal(map[string]any{"scopes": []string{"upload", "read"},
		"names": []string{fmt.Sprintf("user-%d-*", userID)}, "processing": "background", "ttl": ttl})
	var created struct{ Token string }
	_, err := a.do("POST", "/v1/tokens", bytes.NewReader(body), map[string]string{"Content-Type": "application/json"}, &created)
	return created.Token, err
}

type StoredFile struct {
	Name       string `json:"name"`
	Size       int64  `json:"size"`
	StoredSize int64  `json:"stored_size"`
}

type Job struct {
	ID       string         `json:"id"`
	Status   string         `json:"status"`
	Progress float64        `json:"progress"`
	Result   *StoredFile    `json:"result"`
	Error    map[string]any `json:"error"`
}

// Upload envoie un fichier ; en arrière-plan, attend la fin de la compression.
func (a Archon) Upload(path, name string) (*StoredFile, error) {
	file, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	var answer struct {
		StoredFile
		ID string `json:"id"`
	}
	status, err := a.do("PUT", "/v1/files/"+url.PathEscape(name)+"?background=1", file,
		map[string]string{"Prefer": "respond-async"}, &answer)
	if err != nil {
		return nil, err
	}
	if status != http.StatusAccepted {
		return &answer.StoredFile, nil
	}
	for {
		time.Sleep(500 * time.Millisecond)
		var job Job
		if _, err := a.do("GET", "/v1/jobs/"+answer.ID, nil, nil, &job); err != nil {
			return nil, err
		}
		fmt.Printf("  tâche %s : %s %.0f %%\n", job.ID, job.Status, job.Progress*100)
		switch job.Status {
		case "done":
			return job.Result, nil
		case "failed", "cancelled":
			return nil, fmt.Errorf("tâche %s : %s %v", job.ID, job.Status, job.Error)
		}
	}
}

// VerifySignature vérifie X-Archon-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>." + corps)>.
func VerifySignature(secret string, body []byte, header string) bool {
	fields := map[string]string{}
	for _, part := range strings.Split(header, ",") {
		if key, value, ok := strings.Cut(part, "="); ok {
			fields[key] = value
		}
	}
	timestamp, err := strconv.ParseInt(fields["t"], 10, 64)
	if err != nil || time.Since(time.Unix(timestamp, 0)).Abs() > 5*time.Minute {
		return false
	}
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(fields["t"] + "."))
	mac.Write(body)
	given, err := hex.DecodeString(fields["v1"])
	return err == nil && hmac.Equal(given, mac.Sum(nil))
}

// WebhookHandler : http.Handle("/webhooks/archon", WebhookHandler(os.Getenv("ARCHON_WEBHOOK_SECRET")))
func WebhookHandler(secret string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(io.LimitReader(r.Body, 1<<20))
		if !VerifySignature(secret, body, r.Header.Get("X-Archon-Signature")) {
			http.Error(w, "bad signature", http.StatusUnauthorized)
			return
		}
		var event struct {
			Type string
			Data map[string]any
		}
		json.Unmarshal(body, &event)
		fmt.Println("[archon]", event.Type, event.Data["name"])
		w.WriteHeader(http.StatusNoContent)
	}
}

func main() {
	if len(os.Args) != 5 {
		fmt.Fprintln(os.Stderr, "usage: main URL API_KEY FILE NAME")
		os.Exit(2)
	}
	server, apiKey, path, name := os.Args[1], os.Args[2], os.Args[3], os.Args[4]
	token, err := Archon{server, apiKey}.CreateToken(42, 900)
	if err != nil {
		panic(err)
	}
	stored, err := Archon{server, token}.Upload(path, name)
	if err != nil {
		panic(err)
	}
	fmt.Printf("stocké %s : %d -> %d octets\n", stored.Name, stored.Size, stored.StoredSize)
	fmt.Printf("lecture : %s/v1/files/%s?token=%s\n", strings.TrimRight(server, "/"), url.PathEscape(name), token)
}
