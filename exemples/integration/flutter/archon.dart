// ARCHON dans une application Flutter / Dart (Android, iOS, bureau ; Flutter web : voir la fin du fichier).
//
//   dependencies:
//     http: ^1.2.0
//     video_player: ^2.9.0
//
// Le jeton (atk_...) vient de VOTRE backend (route /api/archon-token) : jamais de clé d'API dans l'app.
import 'dart:convert';
import 'dart:io';

import 'package:http/http.dart' as http;
import 'package:video_player/video_player.dart';

class ArchonFile {
  ArchonFile.fromJson(Map<String, dynamic> json)
      : name = json['name'] as String,
        size = json['size'] as int,
        storedSize = json['stored_size'] as int;
  final String name;
  final int size;
  final int storedSize;
}

class Archon {
  Archon(this.server, this.token);

  final String server; // https://archon.example.com
  String token;

  static Future<String> fetchToken(Uri backend) async => (await http.get(backend)).body.trim();

  Uri _uri(String path, [Map<String, String>? query]) => Uri.parse('$server$path').replace(queryParameters: query);

  Map<String, String> get _auth => {'Authorization': 'Bearer $token'};

  /// Envoie un fichier en flux (progression), le service compresse en arrière-plan ; attend qu'il soit stocké.
  Future<ArchonFile> upload(File file, String name, {void Function(double)? onProgress}) async {
    final length = await file.length();
    var sent = 0;
    final request = http.StreamedRequest('PUT', _uri('/v1/files/${Uri.encodeComponent(name)}', {'background': '1'}))
      ..headers.addAll({..._auth, 'Prefer': 'respond-async'})
      ..contentLength = length;
    file.openRead().listen((chunk) {
      sent += chunk.length;
      onProgress?.call(sent / length);
      request.sink.add(chunk);
    }, onDone: request.sink.close, onError: request.sink.addError);
    final response = await http.Response.fromStream(await request.send());
    if (response.statusCode >= 300) throw HttpException('HTTP ${response.statusCode} ${response.body}');
    var json = jsonDecode(response.body) as Map<String, dynamic>;
    if (response.statusCode != 202) return ArchonFile.fromJson(json);
    while (json['status'] != 'done') {
      if (json['status'] == 'failed' || json['status'] == 'cancelled') throw HttpException('tâche ${json['status']}');
      await Future<void>.delayed(const Duration(milliseconds: 500));
      json = jsonDecode((await http.get(_uri('/v1/jobs/${json['id']}'), headers: _auth)).body) as Map<String, dynamic>;
    }
    return ArchonFile.fromJson(json['result'] as Map<String, dynamic>);
  }

  /// Lecture avec avance rapide (plages HTTP) : le jeton passe en paramètre ?token=.
  VideoPlayerController player(String name) =>
      VideoPlayerController.networkUrl(_uri('/v1/files/${Uri.encodeComponent(name)}', {'token': token}));
}

// Dans un widget :
//   final archon = Archon('https://archon.example.com',
//       await Archon.fetchToken(Uri.parse('https://app.example.com/api/archon-token')));
//   final stored = await archon.upload(File(picked.path), 'user-42-${picked.name}',
//       onProgress: (value) => setState(() => progress = value));
//   controller = archon.player(stored.name)..initialize().then((_) => setState(() {}));
//   ... VideoPlayer(controller)
//
// Flutter web ou WebView (webview_flutter) : les composants web de ../web/index.html fonctionnent tels quels.
