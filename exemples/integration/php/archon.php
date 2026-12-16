<?php
// ARCHON depuis PHP 8 (Laravel, Symfony, WordPress) sans extension : jeton côté serveur, envoi, webhooks.
//
//   php exemples/integration/php/archon.php http://127.0.0.1:8080 ark_... video.mp4 user-42-video.mp4
//
// Dans une application : une route /api/archon-token renvoie archon_create_token(...)['token'] à la page,
// qui charge les composants web (voir ../web/index.html, attribut token-url).

function archon_request(string $server, string $credential, string $method, string $path, $body = null,
                        array $headers = []): array {
    $headers[] = "Authorization: Bearer $credential";
    $context = stream_context_create(['http' => [
        'method' => $method, 'header' => implode("\r\n", $headers), 'ignore_errors' => true,
        // Le corps est lu en mémoire : pour de gros fichiers, cURL (CURLOPT_UPLOAD + CURLOPT_INFILE) l'envoie en flux.
        'content' => is_resource($body) ? stream_get_contents($body) : $body, 'timeout' => 600,
    ]]);
    $data = file_get_contents(rtrim($server, '/') . $path, false, $context);
    preg_match('{HTTP/\S+ (\d+)}', $http_response_header[0], $match);
    $status = (int) $match[1];
    if ($status >= 300) {
        throw new RuntimeException("$method $path: HTTP $status $data");
    }
    return [$status, $data === '' ? null : json_decode($data, true)];
}

/** Backend : jeton limité aux fichiers user-ID-* de l'utilisateur connecté. */
function archon_create_token(string $server, string $apiKey, int $userId, array $origins = []): array {
    $options = ['scopes' => ['upload', 'read', 'list'], 'names' => ["user-$userId-*"],
                'processing' => 'background', 'ttl' => 900, 'label' => "php user $userId"];
    if ($origins) {
        $options['origins'] = $origins;
    }
    return archon_request($server, $apiKey, 'POST', '/v1/tokens', json_encode($options),
                          ['Content-Type: application/json'])[1];
}

/** Envoi (compression en arrière-plan) puis attente de la tâche ; renvoie le fichier stocké. */
function archon_upload(string $server, string $token, string $path, string $name): array {
    [$status, $answer] = archon_request($server, $token, 'PUT', '/v1/files/' . rawurlencode($name) . '?background=1',
                                        fopen($path, 'rb'), ['Content-Type: application/octet-stream']);
    while ($status === 202 && in_array($answer['status'], ['queued', 'running'], true)) {
        usleep(500000);
        [, $answer] = archon_request($server, $token, 'GET', "/v1/jobs/{$answer['id']}");
        echo "  tâche {$answer['id']} : {$answer['status']}\n";
    }
    if ($status === 202 && $answer['status'] !== 'done') {
        throw new RuntimeException("tâche {$answer['status']} : " . json_encode($answer['error']));
    }
    return $status === 202 ? $answer['result'] : $answer;
}

/** Webhook : archon_verify_signature($secret, file_get_contents('php://input'), $_SERVER['HTTP_X_ARCHON_SIGNATURE']) */
function archon_verify_signature(string $secret, string $body, string $header, int $tolerance = 300): bool {
    parse_str(str_replace(',', '&', $header), $fields);
    if (!isset($fields['t'], $fields['v1']) || abs(time() - (int) $fields['t']) > $tolerance) {
        return false;
    }
    return hash_equals(hash_hmac('sha256', "{$fields['t']}.$body", $secret), $fields['v1']);
}

if (PHP_SAPI === 'cli' && realpath($argv[0]) === __FILE__) {
    [, $server, $apiKey, $path, $name] = $argv;
    $token = archon_create_token($server, $apiKey, 42)['token'];
    $stored = archon_upload($server, $token, $path, $name);
    echo "stocké {$stored['name']} : {$stored['size']} -> {$stored['stored_size']} octets\n";
    echo 'lecture : ' . rtrim($server, '/') . '/v1/files/' . rawurlencode($name) . "?token=$token\n";
}
