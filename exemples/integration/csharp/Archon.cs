// ARCHON depuis C# / .NET 8 (ASP.NET Core, MAUI, Unity) avec HttpClient : jeton, envoi, suivi, webhooks.
//
//   dotnet new console -o archon-demo && cp exemples/integration/csharp/Archon.cs archon-demo/Program.cs
//   dotnet run --project archon-demo -- http://127.0.0.1:8080 ark_... video.mp4 user-42-video.mp4
using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

if (args.Length != 4) { Console.Error.WriteLine("usage: URL API_KEY FILE NAME"); return 2; }
var (server, apiKey, path, name) = (args[0].TrimEnd('/'), args[1], args[2], args[3]);

var token = await new Archon(server, apiKey).CreateTokenAsync(userId: 42);
var stored = await new Archon(server, token).UploadAsync(path, name);
Console.WriteLine($"stocké {stored.GetProperty("name")} : {stored.GetProperty("size")} -> {stored.GetProperty("stored_size")} octets");
Console.WriteLine($"lecture : {server}/v1/files/{Uri.EscapeDataString(name)}?token={token}");
return 0;

class Archon(string server, string credential)  // clé d'API (backend) ou jeton atk_... (application)
{
    readonly HttpClient http = new() { BaseAddress = new Uri(server.TrimEnd('/') + "/"), Timeout = Timeout.InfiniteTimeSpan,
        DefaultRequestHeaders = { Authorization = new AuthenticationHeaderValue("Bearer", credential) } };

    static async Task<JsonElement> Read(HttpResponseMessage response)
    {
        var text = await response.Content.ReadAsStringAsync();
        if (!response.IsSuccessStatusCode) throw new HttpRequestException($"HTTP {(int)response.StatusCode} {text}");
        return JsonDocument.Parse(text).RootElement;
    }

    /// Backend (route /api/archon-token) : jeton limité aux fichiers user-ID-*.
    public async Task<string> CreateTokenAsync(int userId, int ttl = 900) =>
        (await Read(await http.PostAsJsonAsync("v1/tokens", new {
            scopes = new[] { "upload", "read" }, names = new[] { $"user-{userId}-*" }, processing = "background", ttl,
        }))).GetProperty("token").GetString()!;

    public async Task<JsonElement> UploadAsync(string path, string name)
    {
        await using var file = File.OpenRead(path);
        var response = await http.PutAsync($"v1/files/{Uri.EscapeDataString(name)}?background=1", new StreamContent(file));
        var job = await Read(response);
        if (response.StatusCode != HttpStatusCode.Accepted) return job;
        while (true)
        {
            await Task.Delay(500);
            job = await Read(await http.GetAsync($"v1/jobs/{job.GetProperty("id")}"));
            var status = job.GetProperty("status").GetString();
            Console.WriteLine($"  tâche {job.GetProperty("id").GetString()} : {status}");
            if (status == "done") return job.GetProperty("result");
            if (status is "failed" or "cancelled") throw new InvalidOperationException(job.ToString());
        }
    }

    /// Webhook ASP.NET : VerifySignature(secret, corps brut, Request.Headers["X-Archon-Signature"]).
    public static bool VerifySignature(string secret, byte[] body, string header, int toleranceSeconds = 300)
    {
        var fields = header.Split(',').Select(part => part.Split('=', 2)).Where(p => p.Length == 2)
            .DistinctBy(p => p[0]).ToDictionary(p => p[0], p => p[1]);
        if (!fields.TryGetValue("t", out var t) || !fields.TryGetValue("v1", out var v1) || !long.TryParse(t, out var ts)
            || Math.Abs(DateTimeOffset.UtcNow.ToUnixTimeSeconds() - ts) > toleranceSeconds) return false;
        var expected = HMACSHA256.HashData(Encoding.UTF8.GetBytes(secret), Encoding.UTF8.GetBytes(t + ".").Concat(body).ToArray());
        try { return CryptographicOperations.FixedTimeEquals(expected, Convert.FromHexString(v1)); }
        catch (FormatException) { return false; }
    }
}
