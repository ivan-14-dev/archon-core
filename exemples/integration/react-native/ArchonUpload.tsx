// ARCHON dans React Native / Expo (Capacitor, Ionic : même client, ou les composants web dans la WebView).
//
//   npm install ./archon-sdk-VERSION.tgz expo-document-picker expo-video
//
// Le jeton (atk_...) vient de VOTRE backend (route /api/archon-token) : jamais de clé d'API dans l'app.
import { ArchonClient, isJob, type StoredFile } from "@archon/sdk";
import * as DocumentPicker from "expo-document-picker";
import { useVideoPlayer, VideoView } from "expo-video";
import { useMemo, useState } from "react";
import { Button, Text, View } from "react-native";

const SERVER = "https://archon.example.com";
const TOKEN_URL = "https://app.example.com/api/archon-token";

function Player({ uri }: { uri: string }) {
  // Le lecteur natif lit par plages HTTP (avance rapide) ; l'URL porte le jeton (?token=).
  const player = useVideoPlayer(uri, (instance) => instance.play());
  return <VideoView player={player} nativeControls style={{ width: "100%", aspectRatio: 16 / 9 }} />;
}

export function ArchonUpload({ userId }: { userId: number }) {
  const archon = useMemo(() => new ArchonClient({
    server: SERVER,
    getToken: () => fetch(TOKEN_URL, { credentials: "include" }).then((response) => response.text()),
  }), []);
  const [status, setStatus] = useState("");
  const [uri, setUri] = useState<string | null>(null);

  async function pickAndUpload() {
    const picked = await DocumentPicker.getDocumentAsync({ type: ["video/*", "image/*"] });
    if (picked.canceled) return;
    const asset = picked.assets[0];
    const blob = await (await fetch(asset.uri)).blob();  // fichier local -> Blob
    setStatus("envoi…");
    try {
      const result = await archon.upload(blob, {
        name: `user-${userId}-${asset.name.replace(/[\\/:*?"<>|]/g, "_")}`,
        compression: "background",  // réponse immédiate, le service compresse ensuite
      });
      const file: StoredFile = isJob(result)
        ? await archon.waitJob(result, { onProgress: (job) => setStatus(`compression ${Math.round(job.progress * 100)} %`) })
        : result;
      setStatus(`stocké : ${file.size} → ${file.stored_size} octets`);
      setUri(await archon.mediaUrl(file.name));
    } catch (error) {
      setStatus(`erreur : ${(error as Error).message}`);
    }
  }

  return (
    <View style={{ gap: 12 }}>
      <Button title="Choisir et envoyer" onPress={pickAndUpload} />
      <Text>{status}</Text>
      {uri && <Player uri={uri} />}
    </View>
  );
}
