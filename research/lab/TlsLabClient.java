import java.io.InputStream;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.WebSocket;
import java.nio.ByteBuffer;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyStore;
import java.security.MessageDigest;
import java.security.KeyFactory;
import java.security.PublicKey;
import java.security.spec.X509EncodedKeySpec;
import java.security.interfaces.ECPublicKey;
import java.security.cert.X509Certificate;
import java.security.cert.CertificateException;
import java.net.Socket;
import java.util.Base64;
import java.util.Collection;
import java.util.List;
import java.security.cert.CertificateFactory;
import java.time.Duration;
import java.util.Arrays;
import java.util.concurrent.*;
import javax.net.ssl.*;

/** JVM-only lab client. No Android Keystore or production authentication. */
public class TlsLabClient implements WebSocket.Listener {
    private final BlockingQueue<byte[]> queue = new LinkedBlockingQueue<>();
    private final ByteBuffer input = ByteBuffer.allocate(65536);
    private final ByteBuffer app = ByteBuffer.allocate(65536);
    private final ByteBuffer output = ByteBuffer.allocate(65536);
    private final ByteBuffer empty = ByteBuffer.allocate(0);
    private SSLEngine engine;
    private WebSocket socket;

    @Override public void onOpen(WebSocket ws) { ws.request(1); }
    @Override public CompletionStage<?> onBinary(WebSocket ws, ByteBuffer bytes, boolean last) {
        byte[] copy = new byte[bytes.remaining()];
        bytes.get(copy);
        queue.add(copy);
        ws.request(1);
        return CompletableFuture.completedFuture(null);
    }
    @Override public void onError(WebSocket ws, Throwable error) { queue.add(new byte[0]); }
    @Override public CompletionStage<?> onClose(WebSocket ws, int status, String reason) {
        queue.add(new byte[0]);
        return CompletableFuture.completedFuture(null);
    }

    private void receive() throws Exception {
        byte[] data = queue.poll(5, TimeUnit.SECONDS);
        if (data == null || data.length == 0) throw new IllegalStateException("peer closed/timeout");
        if (data.length > input.remaining()) throw new IllegalStateException("buffer limit");
        input.put(data);
    }
    private SSLEngineResult wrap(ByteBuffer source) throws Exception {
        output.clear();
        SSLEngineResult result = engine.wrap(source, output);
        if (result.getStatus() != SSLEngineResult.Status.OK) throw new SSLException(result.toString());
        output.flip();
        while (output.hasRemaining()) {
            byte[] part = new byte[Math.min(output.remaining(), 83)];
            output.get(part);
            socket.sendBinary(ByteBuffer.wrap(part), true).get(5, TimeUnit.SECONDS);
        }
        return result;
    }
    private SSLEngineResult unwrap() throws Exception {
        while (true) {
            input.flip();
            SSLEngineResult result = engine.unwrap(input, app);
            input.compact();
            if (result.getStatus() == SSLEngineResult.Status.BUFFER_UNDERFLOW) receive();
            else if (result.getStatus() != SSLEngineResult.Status.OK) throw new SSLException(result.toString());
            else return result;
        }
    }
    private void tasks() {
        Runnable task;
        while ((task = engine.getDelegatedTask()) != null) task.run();
    }
    private static final class PinTrust extends X509ExtendedTrustManager {
        private final byte[] pin;
        private final String hostname;

        PinTrust(String encoded, String hostname) throws Exception {
            pin = Base64.getUrlDecoder().decode(encoded);
            if (!Base64.getUrlEncoder().withoutPadding().encodeToString(pin).equals(encoded))
                throw new CertificateException("Invalid QR encoding");
            PublicKey key = KeyFactory.getInstance("EC").generatePublic(new X509EncodedKeySpec(pin));
            if (!(key instanceof ECPublicKey) || ((ECPublicKey) key).getParams().getCurve().getField().getFieldSize() != 256
                    || !MessageDigest.isEqual(key.getEncoded(), pin))
                throw new CertificateException("Invalid QR key");
            this.hostname = hostname;
        }

        private void verify(X509Certificate[] chain) throws CertificateException {
            try {
                if (chain == null || chain.length != 1) throw new CertificateException("Invalid chain");
                X509Certificate leaf = chain[0];
                leaf.checkValidity();
                if (!MessageDigest.isEqual(pin, leaf.getPublicKey().getEncoded()))
                    throw new CertificateException("Server key mismatch");
                leaf.verify(leaf.getPublicKey());
                if (leaf.getBasicConstraints() != -1) throw new CertificateException("Unexpected CA");
                boolean host = false;
                Collection<List<?>> names = leaf.getSubjectAlternativeNames();
                if (names != null) for (List<?> name : names)
                    if (name.size() >= 2 && Integer.valueOf(2).equals(name.get(0))
                            && hostname.equals(name.get(1))) host = true;
                if (!host) throw new CertificateException("Server identity mismatch");
            } catch (CertificateException ex) { throw ex; }
              catch (Exception ex) { throw new CertificateException("Invalid server certificate", ex); }
        }
        public void checkServerTrusted(X509Certificate[] c, String a) throws CertificateException { verify(c); }
        public void checkServerTrusted(X509Certificate[] c, String a, Socket s) throws CertificateException { verify(c); }
        public void checkServerTrusted(X509Certificate[] c, String a, SSLEngine e) throws CertificateException { verify(c); }
        public void checkClientTrusted(X509Certificate[] c, String a) throws CertificateException { throw new CertificateException("No client trust"); }
        public void checkClientTrusted(X509Certificate[] c, String a, Socket s) throws CertificateException { checkClientTrusted(c,a); }
        public void checkClientTrusted(X509Certificate[] c, String a, SSLEngine e) throws CertificateException { checkClientTrusted(c,a); }
        public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
    }

    private void run(String address, String certificate, String mode) throws Exception {
        KeyStore trust = KeyStore.getInstance(KeyStore.getDefaultType());
        trust.load(null, null);
        if (mode.equals("cert")) try (InputStream stream = Files.newInputStream(Path.of(certificate))) {
            trust.setCertificateEntry("lab", CertificateFactory.getInstance("X.509").generateCertificate(stream));
        }
        TrustManagerFactory tm = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        tm.init(trust);
        SSLContext context = SSLContext.getInstance("TLSv1.3");
        String hostname = mode.equals("probe") ? "rak-ha.internal" : "localhost";
        if (mode.equals("cert")) context.init(null, tm.getTrustManagers(), null);
        else context.init(null, new TrustManager[]{new PinTrust(certificate, hostname)}, null);
        engine = context.createSSLEngine(hostname, 443);
        engine.setUseClientMode(true);
        engine.setEnabledProtocols(new String[]{"TLSv1.3"});
        SSLParameters parameters = engine.getSSLParameters();
        parameters.setEndpointIdentificationAlgorithm("HTTPS");
        engine.setSSLParameters(parameters);
        socket = HttpClient.newHttpClient().newWebSocketBuilder().connectTimeout(Duration.ofSeconds(5))
                .buildAsync(URI.create(address), this).get(5, TimeUnit.SECONDS);
        try {
            engine.beginHandshake();
            while (true) {
                switch (engine.getHandshakeStatus()) {
                    case NEED_WRAP -> wrap(empty);
                    case NEED_UNWRAP, NEED_UNWRAP_AGAIN -> unwrap();
                    case NEED_TASK -> tasks();
                    case FINISHED, NOT_HANDSHAKING -> { break; }
                }
                if (engine.getHandshakeStatus() == SSLEngineResult.HandshakeStatus.NOT_HANDSHAKING) break;
            }
            if (!"TLSv1.3".equals(engine.getSession().getProtocol())) throw new SSLException("wrong version");
            if (mode.equals("probe")) {
                byte[] request = "{\"id\":1,\"op\":\"capabilities\"}".getBytes(java.nio.charset.StandardCharsets.US_ASCII);
                ByteBuffer message = ByteBuffer.allocate(4 + request.length).putInt(request.length).put(request);
                message.flip();
                while (message.hasRemaining()) wrap(message);
                while (app.position() < 4) { unwrap(); tasks(); }
                int size = app.getInt(0);
                if (size <= 0 || size > 65532) throw new SSLException("Invalid response size");
                while (app.position() < 4 + size) { unwrap(); tasks(); }
                app.flip(); app.getInt(); byte[] body = new byte[size]; app.get(body);
                String response = new String(body, java.nio.charset.StandardCharsets.US_ASCII);
                if (!response.equals("{\"id\":1,\"ok\":false,\"error\":\"forbidden\"}")) throw new SSLException("Unexpected unauthenticated response");
                System.out.println("QR SPKI handshake and HA framed probe OK");
                return;
            }
            ByteBuffer ping = ByteBuffer.wrap(new byte[]{112,105,110,103});
            while (ping.hasRemaining()) wrap(ping);
            while (app.position() < 4) {
                unwrap();
                tasks();
            }
            app.flip();
            byte[] actual = new byte[app.remaining()];
            app.get(actual);
            if (!Arrays.equals(actual, new byte[]{112,111,110,103})) throw new SSLException("wrong response");
            System.out.println("TLSv1.3 JVM round trip OK");
        } finally { socket.abort(); }
    }
    public static void main(String[] args) throws Exception { new TlsLabClient().run(args[0], args[1], args.length > 2 ? args[2] : "cert"); }
}
