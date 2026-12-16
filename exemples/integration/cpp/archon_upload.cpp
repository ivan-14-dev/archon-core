// ARCHON depuis C++17 avec libcurl : envoi en flux avec un jeton, suivi de la tâche, lecture par plages.
//
//   g++ -std=c++17 -O2 exemples/integration/cpp/archon_upload.cpp -lcurl -o archon_upload
//   ./archon_upload http://127.0.0.1:8080 atk_... video.mp4 user-42-video.mp4
//
// Le jeton (atk_...) vient de votre backend (archon token create, POST /v1/tokens).
// Pour un JSON complet, utilisez nlohmann/json ; ici quelques champs sont lus simplement.
#include <curl/curl.h>

#include <chrono>
#include <cstdio>
#include <iostream>
#include <memory>
#include <regex>
#include <stdexcept>
#include <string>
#include <thread>

static size_t collect(char *data, size_t size, size_t count, void *out) {
    static_cast<std::string *>(out)->append(data, size * count);
    return size * count;
}

static std::string field(const std::string &json, const std::string &name) {
    std::smatch match;
    if (std::regex_search(json, match, std::regex("\"" + name + "\"\\s*:\\s*\"?([^\",}]*)"))) return match[1];
    return "";
}

struct Response {
    long status = 0;
    std::string body;
};

static Response request(const std::string &url, const std::string &token, FILE *upload = nullptr, curl_off_t size = 0,
                        const char *range = nullptr) {
    std::unique_ptr<CURL, decltype(&curl_easy_cleanup)> curl(curl_easy_init(), curl_easy_cleanup);
    Response response;
    std::string authorization = "Authorization: Bearer " + token;
    curl_slist *headers = curl_slist_append(nullptr, authorization.c_str());
    headers = curl_slist_append(headers, "Prefer: respond-async");
    curl_easy_setopt(curl.get(), CURLOPT_URL, url.c_str());
    curl_easy_setopt(curl.get(), CURLOPT_HTTPHEADER, headers);
    curl_easy_setopt(curl.get(), CURLOPT_WRITEFUNCTION, collect);
    curl_easy_setopt(curl.get(), CURLOPT_WRITEDATA, &response.body);
    if (upload) {  // PUT en flux : le fichier n'est jamais chargé en mémoire
        curl_easy_setopt(curl.get(), CURLOPT_UPLOAD, 1L);
        curl_easy_setopt(curl.get(), CURLOPT_READDATA, upload);
        curl_easy_setopt(curl.get(), CURLOPT_INFILESIZE_LARGE, size);
    }
    if (range) curl_easy_setopt(curl.get(), CURLOPT_RANGE, range);
    CURLcode code = curl_easy_perform(curl.get());
    curl_slist_free_all(headers);
    if (code != CURLE_OK) throw std::runtime_error(curl_easy_strerror(code));
    curl_easy_getinfo(curl.get(), CURLINFO_RESPONSE_CODE, &response.status);
    if (response.status >= 300) throw std::runtime_error("HTTP " + std::to_string(response.status) + " " + response.body);
    return response;
}

int main(int argc, char **argv) {
    if (argc != 5) {
        std::cerr << "usage: archon_upload URL TOKEN FILE NAME\n";
        return 2;
    }
    std::string server = argv[1], token = argv[2], name = argv[4];
    while (!server.empty() && server.back() == '/') server.pop_back();
    curl_global_init(CURL_GLOBAL_DEFAULT);
    try {
        std::unique_ptr<CURL, decltype(&curl_easy_cleanup)> curl(curl_easy_init(), curl_easy_cleanup);
        std::unique_ptr<char, decltype(&curl_free)> escaped(curl_easy_escape(curl.get(), name.c_str(), 0), curl_free);
        std::string file_url = server + "/v1/files/" + escaped.get();

        std::unique_ptr<FILE, decltype(&fclose)> file(std::fopen(argv[3], "rb"), fclose);
        if (!file) throw std::runtime_error(std::string("cannot open ") + argv[3]);
        std::fseek(file.get(), 0, SEEK_END);
        curl_off_t size = std::ftell(file.get());
        std::rewind(file.get());

        Response answer = request(file_url + "?background=1", token, file.get(), size);
        if (answer.status == 202) {  // compression en arrière-plan : suivre la tâche
            std::string job = server + "/v1/jobs/" + field(answer.body, "id");
            for (std::string status = field(answer.body, "status"); status != "done";) {
                std::this_thread::sleep_for(std::chrono::milliseconds(500));
                answer = request(job, token);
                status = field(answer.body, "status");
                std::cout << "  tâche : " << status << " " << field(answer.body, "progress") << "\n";
                if (status == "failed" || status == "cancelled") throw std::runtime_error(answer.body);
            }
            answer.body = answer.body.substr(answer.body.find("\"result\""));
        }
        std::cout << "stocké " << field(answer.body, "name") << " : " << field(answer.body, "size") << " -> "
                  << field(answer.body, "stored_size") << " octets\n";

        // Lecture d'une plage (avance rapide d'un lecteur) : seuls les blocs utiles sont décompressés.
        Response part = request(file_url, token, nullptr, 0, "0-99");
        std::cout << "plage 0-99 : HTTP " << part.status << ", " << part.body.size() << " octets\n";
    } catch (const std::exception &error) {
        std::cerr << "erreur : " << error.what() << "\n";
        curl_global_cleanup();
        return 1;
    }
    curl_global_cleanup();
    return 0;
}
