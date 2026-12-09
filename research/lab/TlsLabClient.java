import java.io.InputStream;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.WebSocket;
import java.nio.ByteBuffer;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyStore;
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
    private void run(String address, String certificate) throws Exception {
        KeyStore trust = KeyStore.getInstance(KeyStore.getDefaultType());
        trust.load(null, null);
        try (InputStream stream = Files.newInputStream(Path.of(certificate))) {
            trust.setCertificateEntry("lab", CertificateFactory.getInstance("X.509").generateCertificate(stream));
        }
        TrustManagerFactory tm = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm());
        tm.init(trust);
        SSLContext context = SSLContext.getInstance("TLSv1.3");
        context.init(null, tm.getTrustManagers(), null);
        engine = context.createSSLEngine("localhost", 443);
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
    public static void main(String[] args) throws Exception { new TlsLabClient().run(args[0], args[1]); }
}
