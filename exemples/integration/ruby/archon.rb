# ARCHON depuis Ruby (Rails, Sinatra) avec Net::HTTP : jeton côté serveur, envoi, webhooks.
#
#   ruby exemples/integration/ruby/archon.rb http://127.0.0.1:8080 ark_... video.mp4 user-42-video.mp4
require "json"
require "net/http"
require "openssl"
require "uri"

class Archon
  def initialize(server, credential) # clé d'API (backend) ou jeton atk_... (application)
    @server = server.chomp("/")
    @credential = credential
  end

  def request(method, path, body: nil, headers: {})
    uri = URI(@server + path)
    request = Net::HTTPGenericRequest.new(method, !body.nil?, true, uri.request_uri,
                                          { "Authorization" => "Bearer #{@credential}" }.merge(headers))
    if body.respond_to?(:read)
      request.body_stream = body
      request["Content-Length"] = body.size.to_s
    else
      request.body = body
    end
    response = Net::HTTP.start(uri.host, uri.port, use_ssl: uri.scheme == "https") { |http| http.request(request) }
    raise "#{method} #{path}: HTTP #{response.code} #{response.body}" unless response.code.start_with?("2")
    [response.code.to_i, response.body.to_s.empty? ? nil : JSON.parse(response.body)]
  end

  # Backend : jeton limité aux fichiers user-ID-* (dans Rails : render plain: token dans /api/archon-token).
  def create_token(user_id, ttl: 900)
    options = { scopes: %w[upload read], names: ["user-#{user_id}-*"], processing: "background", ttl: ttl }
    request("POST", "/v1/tokens", body: options.to_json, headers: { "Content-Type" => "application/json" })[1]
  end

  def upload(path, name)
    status, answer = File.open(path, "rb") do |file|
      request("PUT", "/v1/files/#{URI.encode_www_form_component(name).gsub('+', '%20')}?background=1", body: file)
    end
    return answer unless status == 202

    loop do
      sleep 0.5
      answer = request("GET", "/v1/jobs/#{answer['id']}")[1]
      puts "  tâche #{answer['id']} : #{answer['status']}"
      return answer["result"] if answer["status"] == "done"
      raise "tâche #{answer['status']} : #{answer['error']}" if %w[failed cancelled].include?(answer["status"])
    end
  end

  # Webhook : Archon.verify_signature(secret, request.raw_post, request.headers["X-Archon-Signature"])
  def self.verify_signature(secret, body, header, tolerance: 300)
    fields = header.to_s.split(",").to_h { |part| part.split("=", 2) }
    return false unless fields["t"] && fields["v1"] && (Time.now.to_i - fields["t"].to_i).abs <= tolerance

    expected = OpenSSL::HMAC.hexdigest("SHA256", secret, "#{fields['t']}.#{body}")
    OpenSSL.fixed_length_secure_compare(expected, fields["v1"]) rescue false
  end
end

if $PROGRAM_NAME == __FILE__
  server, api_key, path, name = ARGV
  token = Archon.new(server, api_key).create_token(42)["token"]
  stored = Archon.new(server, token).upload(path, name)
  puts "stocké #{stored['name']} : #{stored['size']} -> #{stored['stored_size']} octets"
  puts "lecture : #{server.chomp('/')}/v1/files/#{name}?token=#{token}"
end
