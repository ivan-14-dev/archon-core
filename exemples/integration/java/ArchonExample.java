// ARCHON depuis Java 11+ (serveur Spring/Jakarta, Android avec java.net.http indisponible : voir ../kotlin).
// Sans dépendance : en production, lisez le JSON avec Jackson ou Gson.
//
//   java exemples/integration/java/ArchonExample.java http://127.0.0.1:8080 ark_... video.mp4 user-42-video.mp4
//
// 1. le backend crée un jeton limité (clé d'API) ; 2. l'application envoie avec ce jeton, compression en
// arrière-plan ; 3. elle suit la tâche ; 4. le lecteur (ExoPlayer, navigateur) lit l'URL ?token=.

import java.net.URI;
import java.net.URLEncoder;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Path;
import java.security.MessageDigest;
import java.util.HexFormat;
import java.util.regex.Matcher;
import java.util.regex.Pattern;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

public class ArchonExample {
    static final HttpClient HTTP = HttpClient.newHttpClient();

    static String field(String json, String name) {
        Matcher match = Pattern.compile("\"" + name + "\"\\s*:\\s*(\"([^\"]*)\"|[-0-9.]+|null|true|false)").matcher(json);
        if (!match.find()) return null;
        return match.group(2) != null ? match.group(2) : match.group(1);
    }

    static String send(HttpRequest request, int... expected) throws Exception {
        HttpResponse<String> response = HTTP.send(request, HttpResponse.BodyHandlers.ofString());
        for (int status : expected) if (response.statusCode() == status) return response.body();
        throw new IllegalStateException(request.method() + " " + request.uri().getPath() + ": HTTP "
                + response.statusCode() + " " + response.body());
    }

    /** Backend : jeton pour un utilisateur (ses fichiers user-ID-*, 15 minutes, envoi et lecture). */
    static String createToken(String server, String apiKey, long userId) throws Exception {
        String body = "{\"scopes\":[\"upload\",\"read\"],\"names\":[\"user-" + userId + "-*\"],"
                + "\"processing\":\"background\",\"ttl\":900,\"label\":\"java user " + userId + "\"}";
        return field(send(HttpRequest.newBuilder(URI.create(server + "/v1/tokens"))
                .header("Authorization", "Bearer " + apiKey).header("Content-Type", "application/json")
                .POST(HttpRequest.BodyPublishers.ofString(body)).build(), 201), "token");
    }

    /** Application : envoi d'un fichier ; avec processing=background, le service répond 202 et une tâche. */
    static String upload(String server, String token, Path file, String name) throws Exception {
        String json = send(HttpRequest.newBuilder(URI.create(server + "/v1/files/" + encode(name) + "?background=1"))
                .header("Authorization", "Bearer " + token).header("Prefer", "respond-async")
                .PUT(HttpRequest.BodyPublishers.ofFile(file)).build(), 200, 201, 202);
        if (!"queued".equals(field(json, "status")) && !"running".equals(field(json, "status"))) return json;
        String id = field(json, "id");
        while (true) {
            Thread.sleep(500);
            json = send(HttpRequest.newBuilder(URI.create(server + "/v1/jobs/" + id))
                    .header("Authorization", "Bearer " + token).build(), 200);
            String status = field(json, "status");
            System.out.println("  tâche " + id + " : " + status + " " + field(json, "progress"));
            if ("done".equals(status)) return json.substring(json.indexOf("\"result\""));
            if ("failed".equals(status) || "cancelled".equals(status)) throw new IllegalStateException(json);
        }
    }

    /** Webhook : X-Archon-Signature = t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>." + corps)>. */
    static boolean verifySignature(String secret, byte[] body, String header) throws Exception {
        String t = null, v1 = null;
        for (String part : header.split(",")) {
            if (part.startsWith("t=")) t = part.substring(2);
            if (part.startsWith("v1=")) v1 = part.substring(3);
        }
        try {
            if (t == null || v1 == null || Math.abs(System.currentTimeMillis() / 1000 - Long.parseLong(t)) > 300) return false;
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(secret.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
            mac.update((t + ".").getBytes(StandardCharsets.UTF_8));
            return MessageDigest.isEqual(mac.doFinal(body), HexFormat.of().parseHex(v1));
        } catch (IllegalArgumentException malformed) {  // t ou v1 illisible
            return false;
        }
    }

    static String encode(String value) {
        return URLEncoder.encode(value, StandardCharsets.UTF_8).replace("+", "%20");
    }

    public static void main(String[] args) throws Exception {
        String server = args[0].replaceAll("/+$", ""), apiKey = args[1], name = args[3];
        String token = createToken(server, apiKey, 42);
        System.out.println("jeton " + token.substring(0, 16) + "...");
        String stored = upload(server, token, Path.of(args[2]), name);
        System.out.println("stocké " + field(stored, "name") + " : " + field(stored, "size") + " -> "
                + field(stored, "stored_size") + " octets");
        System.out.println("lecture : " + server + "/v1/files/" + encode(name) + "?token=" + token);
    }
}
