# macOS's system curl can consult Keychain even when given --cacert. Use an
# empty certificate store and add only the explicitly authorized private CA.
require "net/http"
require "openssl"
require "uri"

begin
  ca_path, address, destination = ARGV
  uri = URI.parse(address)
  unless uri.is_a?(URI::HTTPS) && uri.host && !uri.userinfo && !uri.fragment
    abort "BenchLab download requires an HTTPS URL without credentials"
  end

  store = OpenSSL::X509::Store.new
  store.add_file(ca_path)
  anchors = File.binread(ca_path).scan(/-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----/m)
                .map { |pem| OpenSSL::X509::Certificate.new(pem).to_der }
  verified_anchor = false
  http = Net::HTTP.new(uri.host, uri.port, nil)
  http.use_ssl = true
  http.cert_store = store
  http.verify_mode = OpenSSL::SSL::VERIFY_PEER
  http.verify_callback = proc do |verified, context|
    root = context.chain&.last
    accepted = verified && root && anchors.include?(root.to_der)
    verified_anchor = true if accepted && context.error_depth == 0
    !!accepted
  end
  http.min_version = OpenSSL::SSL::TLS1_2_VERSION
  http.open_timeout = 10
  http.read_timeout = 15
  http.max_retries = 0
  request = Net::HTTP::Get.new(uri.request_uri, "Accept-Encoding" => "identity")
  deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) + 120
  received = 0
  http.start do |connection|
    # System LibreSSL can fall back to Keychain after its verification callback
    # rejects a chain. Require the explicit private anchor before sending HTTP.
    abort "BenchLab certificate chain did not verify to the supplied private CA" unless verified_anchor
    connection.request(request) do |response|
      abort "BenchLab download failed (HTTP #{response.code})" unless response.code == "200"
      File.open(destination, "wb", 0600) do |out|
        response.read_body do |chunk|
          received += chunk.bytesize
          if received > 128 * 1024 * 1024 || Process.clock_gettime(Process::CLOCK_MONOTONIC) > deadline
            abort "BenchLab download exceeded its size or time limit"
          end
          out.write(chunk)
        end
      end
    end
  end
rescue URI::Error, OpenSSL::SSL::SSLError, IOError, SystemCallError, SocketError, Timeout::Error => error
  abort "BenchLab HTTPS download failed: #{error.message}"
end
