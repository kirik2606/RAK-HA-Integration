package ru.rak.ha.lab;

import android.app.Activity;
import android.app.Instrumentation;
import android.content.Context;
import android.content.SharedPreferences;
import android.os.Bundle;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import org.json.JSONArray;
import org.json.JSONObject;
import java.nio.charset.StandardCharsets;
import java.security.*;
import java.security.cert.*;
import java.security.spec.ECGenParameterSpec;
import java.util.Collection;
import java.util.List;
import java.util.concurrent.*;
import javax.net.ssl.*;
import okhttp3.*;

/** Disposable emulator fixture, NOT the RAK HA app or a production client. */
public final class ProbeInstrumentation extends Instrumentation {
    private static final String ALIAS = "rak-ha-ci-proof";
    private Bundle args;
    @Override public void onCreate(Bundle arguments) {
        super.onCreate(arguments);
        args = arguments;
        start();
    }
    private static void require(boolean value) {
        if (!value) throw new IllegalStateException("Probe assertion failed");
    }
    private static String b64(byte[] value) {
        return Base64.encodeToString(value, Base64.URL_SAFE | Base64.NO_PADDING | Base64.NO_WRAP);
    }
    private static byte[] unb64(String value) {
        byte[] raw = Base64.decode(value, Base64.URL_SAFE | Base64.NO_PADDING | Base64.NO_WRAP);
        require(b64(raw).equals(value));
        return raw;
    }
    private static byte[] ascii(String value) { return value.getBytes(StandardCharsets.US_ASCII); }
    private static JSONArray array(String... fields) {
        JSONArray result = new JSONArray();
        for (String field : fields) result.put(field);
        return result;
    }
    private static KeyStore keys() throws Exception {
        KeyStore ks = KeyStore.getInstance("AndroidKeyStore");
        ks.load(null);
        return ks;
    }
    private static void createKey() throws Exception {
        KeyStore ks = keys();
        if (ks.containsAlias(ALIAS)) ks.deleteEntry(ALIAS);
        KeyPairGenerator generator = KeyPairGenerator.getInstance("EC", "AndroidKeyStore");
        generator.initialize(new KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_SIGN)
                .setAlgorithmParameterSpec(new ECGenParameterSpec("secp256r1"))
                .setDigests(KeyProperties.DIGEST_SHA256)
                .setUserAuthenticationRequired(false).build());
        generator.generateKeyPair();
    }
    private static byte[] publicKey() throws Exception {
        return keys().getCertificate(ALIAS).getPublicKey().getEncoded();
    }
    private static String sign(JSONArray transcript) throws Exception {
        PrivateKey key = (PrivateKey) keys().getKey(ALIAS, null);
        require(key != null && key.getEncoded() == null);
        Signature signature = Signature.getInstance("SHA256withECDSA");
        signature.initSign(key);
        signature.update(ascii(transcript.toString()));
        return b64(signature.sign());
    }

    private static final class PinTrust implements X509TrustManager {
        final byte[] pin;
        volatile boolean mismatch;
        PinTrust(String encoded) { pin = unb64(encoded); }
        public void checkClientTrusted(X509Certificate[] c, String a) throws CertificateException {
            throw new CertificateException("Client chain not accepted");
        }
        public X509Certificate[] getAcceptedIssuers() { return new X509Certificate[0]; }
        public void checkServerTrusted(X509Certificate[] chain, String authType) throws CertificateException {
            try {
                if (chain == null || chain.length != 1) throw new CertificateException("Chain");
                X509Certificate cert = chain[0];
                if (!MessageDigest.isEqual(cert.getPublicKey().getEncoded(), pin)) {
                    mismatch = true;
                    throw new CertificateException("QR pin mismatch");
                }
                cert.checkValidity();
                cert.verify(cert.getPublicKey());
                if (cert.getBasicConstraints() != -1) throw new CertificateException("Unexpected CA");
                boolean host = false;
                Collection<List<?>> names = cert.getSubjectAlternativeNames();
                if (names != null) for (List<?> name : names)
                    if (name.size() >= 2 && Integer.valueOf(2).equals(name.get(0))
                        && "rak-ha.internal".equals(name.get(1))) host = true;
                if (!host) throw new CertificateException("SAN mismatch");
            } catch (CertificateException error) { throw error; }
              catch (Exception error) { throw new CertificateException("Invalid certificate", error); }
        }
    }

    private static final class Channel implements AutoCloseable {
        final PinTrust trust;
        final OkHttpClient client;
        final String origin;
        String token;
        int rid;
        Channel(String pin, String origin) throws Exception {
            this.origin = origin;
            require(origin.startsWith("https://"));
            trust = new PinTrust(pin);
            SSLContext tls = SSLContext.getInstance("TLSv1.3");
            tls.init(null, new TrustManager[]{trust}, null);
            client = new OkHttpClient.Builder().proxy(java.net.Proxy.NO_PROXY)
                .sslSocketFactory(tls.getSocketFactory(), trust)
                .connectionSpecs(java.util.Collections.singletonList(new ConnectionSpec.Builder(ConnectionSpec.MODERN_TLS)
                    .tlsVersions(TlsVersion.TLS_1_3).build()))
                .connectTimeout(10, TimeUnit.SECONDS).readTimeout(35, TimeUnit.SECONDS)
                .retryOnConnectionFailure(false).followRedirects(false).followSslRedirects(false).build();
        }
        JSONObject post(String op, JSONObject body, int expected) throws Exception {
            Request.Builder builder = new Request.Builder()
                .url(origin + "/api/rak_ha/v2/" + op)
                .post(RequestBody.create(body.toString(), MediaType.get("application/json")));
            if (token != null) builder.header("X-RAK-Session", token);
            try (Response response = client.newCall(builder.build()).execute()) {
                require(response.code() == expected);
                require(response.handshake() != null && response.handshake().tlsVersion() == TlsVersion.TLS_1_3);
                byte[] raw = response.body().bytes();
                require(raw.length > 0 && raw.length <= 65536);
                return new JSONObject(new String(raw, StandardCharsets.UTF_8));
            }
        }
        void connect() throws Exception {
            JSONObject data = post("session", new JSONObject(), 201);
            require(data.getInt("api_version") == 2);
            token = data.getString("session");
            require(token.matches("[A-Za-z0-9_-]{43}"));
        }
        JSONObject call(String op, JSONObject fields) throws Exception {
            JSONObject request = fields == null ? new JSONObject() : fields;
            request.put("id", ++rid).put("op", op);
            JSONObject response = post(op, request, 200);
            require(response.getInt("id") == rid);
            if ("session.close".equals(op)) token = null;
            return response;
        }
        JSONObject ok(String op, JSONObject fields) throws Exception {
            JSONObject response = call(op, fields);
            require(response.getBoolean("ok"));
            return response.getJSONObject("result");
        }
        void denied(String op, JSONObject fields) throws Exception {
            require(!call(op, fields).getBoolean("ok"));
        }
        @Override public void close() {
            if (token != null) try { call("session.close", null); } catch (Exception ignored) {}
            client.dispatcher().executorService().shutdownNow();
            client.connectionPool().evictAll();
        }
    }
    @Override public void onStart() {
        Bundle result = new Bundle();
        try {
            String mode = args.getString("mode");
            Context context = getTargetContext();
            SharedPreferences prefs = context.getSharedPreferences("synthetic", Context.MODE_PRIVATE);
            if ("pair".equals(mode) || "wrong_pin".equals(mode)) {
                JSONObject qr = new JSONObject(new String(unb64(args.getString("qr")), StandardCharsets.UTF_8));
                String server = qr.getString("server_id"), pin = qr.getString("server_public_key");
                String origin = qr.getString("local_url");
                require(qr.getInt("pairing_version") == 2);
                try (Channel channel = new Channel(pin, origin)) {
                    if ("wrong_pin".equals(mode)) {
                        boolean rejected = false;
                        try { channel.connect(); } catch (Exception failure) { rejected = channel.trust.mismatch; }
                        require(rejected && channel.rid == 0);
                    } else {
                        channel.connect();
                        JSONObject info = channel.ok("server.info", null);
                        require(info.getInt("api_version") == 2 && server.equals(info.getString("server_id")));
                        channel.denied("vehicle.state", null);
                        createKey();
                        byte[] pub = publicKey();
                        String invitation = qr.getString("invitation_id");
                        JSONObject begin = channel.ok("pair.begin", new JSONObject()
                            .put("invitation_id", invitation).put("invitation", qr.getString("invitation"))
                            .put("public_key", b64(pub)));
                        String sig = sign(array("RAK-HA-pairing-lab-v1", server, invitation,
                            begin.getString("challenge"), begin.getString("channel"),
                            b64(MessageDigest.getInstance("SHA-256").digest(pub))));
                        JSONObject proof = channel.ok("pair.prove", new JSONObject()
                            .put("invitation_id", invitation).put("signature", sig));
                        require(proof.getBoolean("approval_required"));
                        String clientId = proof.getString("client_id");
                        require(prefs.edit().putString("server", server).putString("pin", pin)
                            .putString("client", clientId).putString("origin", origin).commit());
                        result.putString("code", proof.getString("code"));
                        result.putString("client_id", clientId);
                    }
                }
            } else {
                String server = prefs.getString("server", ""), pin = prefs.getString("pin", "");
                String clientId = prefs.getString("client", "");
                try (Channel channel = new Channel(pin, prefs.getString("origin", ""))) {
                    channel.connect();
                    JSONObject info = channel.ok("server.info", null);
                    require(server.equals(info.getString("server_id")));
                    JSONObject challenge = channel.ok("auth.challenge", new JSONObject().put("client_id",clientId));
                    require(server.equals(challenge.getString("server_id")) && clientId.equals(challenge.getString("client_id")));
                    JSONObject proof = channel.call("auth.prove", new JSONObject().put("signature",
                        sign(array("RAK-HA-auth-lab-v1", server, clientId,
                            challenge.getString("connection_id"), challenge.getString("nonce")))));
                    if ("revoked".equals(mode)) {
                        require(!proof.getBoolean("ok")); channel.denied("vehicle.state", null);
                    } else {
                        require(proof.getBoolean("ok") && proof.getJSONObject("result").getBoolean("authenticated"));
                        JSONObject caps = channel.ok("capabilities", null);
                        if ("full".equals(mode)) {
                            require(caps.getJSONArray("permissions").length()==33
                                && caps.getBoolean("scenario_management_available"));
                            java.util.Set<String> permissions=new java.util.HashSet<>();
                            org.json.JSONArray grants=caps.getJSONArray("permissions");
                            for(int i=0;i<grants.length();i++)permissions.add(grants.getString(i));
                            java.util.Set<String> expected = new java.util.HashSet<>(java.util.Arrays.asList(
                                "vehicle.read","vehicle.history","vehicle.events","vehicle.location",
                                "scenario.read","scenario.create","scenario.delete","scenario.control"));
                            for(String action:new String[]{"guard_on","guard_off","start","stop","autolaunch_extend","trunk_open","search_on","search_off","heater_on","heater_off","trunk_close","heater_extend","preheat_on","preheat_off","fan_on","fan_off","video_on","video_off","comfort_on","comfort_off","alarm_on","alarm_off","siren_on","siren_off","autolaunch_combined"})
                                expected.add("command."+action);
                            require(permissions.equals(expected));
                            require(caps.getInt("additional_action_catalog_version")==1
                                && caps.getJSONArray("additional_actions").length()==0);
                        } else {
                            require(caps.getJSONArray("permissions").length()==1
                                && "vehicle.read".equals(caps.getJSONArray("permissions").getString(0))
                                && !caps.getBoolean("commands_available"));
                        }
                        JSONObject fields = channel.ok("vehicle.state", null).getJSONObject("fields");
                        require(fields.getJSONObject("speed").getDouble("value")==Double.parseDouble(args.getString("speed")));
                        require(fields.length()==34);
                        require(fields.getJSONObject("battery_voltage").getDouble("value")==12.5);
                        require(fields.getJSONObject("battery_voltage").getString("unit").equals("V"));
                        require(fields.getJSONObject("temperature").getDouble("value")==20);
                        require(fields.getJSONObject("outside_temperature").getDouble("value")==-8);
                        require(fields.getJSONObject("engine_temperature").getDouble("value")==80);
                        require(fields.getJSONObject("gsm_level").getDouble("value")==55);
                        require(fields.getJSONObject("front_pass_door").getBoolean("value"));
                        require(!fields.getJSONObject("driver_door").getBoolean("value"));
                        require(fields.getJSONObject("sim_vendor").getString("value").equals("Synthetic operator"));
                        require(fields.getJSONObject("sim_balance").getDouble("value")==-12.5);
                        require(fields.getJSONObject("driver_seat_heating").getString("value").equals("On"));
                        if ("full".equals(mode)) {
                            JSONObject geo = channel.ok("vehicle.location", null).getJSONObject("fields");
                            require(geo.length()==7);
                            require(geo.getJSONObject("latitude").getDouble("value")==52 ||
                                    geo.getJSONObject("latitude").getDouble("value")==48);
                            require(geo.getJSONObject("longitude").getDouble("value")==4);
                            require(geo.getJSONObject("gps").getBoolean("value"));
                            require(geo.getJSONObject("satellites").getInt("value")==13);
                            require(geo.getJSONObject("gnss_speed").getDouble("value")==41);
                            require(geo.getJSONObject("altitude").getDouble("value")==30);
                            require(geo.getJSONObject("azimuth").getDouble("value")==180);
                            channel.ok("scenario.list", null);
                        } else {
                            channel.denied("vehicle.location", null);
                            channel.denied("scenario.list", null);
                        }
                        channel.ok("session.close", null);
                    }
                }
            }
            result.putString("probe", "PASS");
            finish(Activity.RESULT_OK, result);
        } catch (Throwable failure) {
            // No secret, transcript or private key in log output.
            result.putString("probe", "FAIL_" + failure.getClass().getSimpleName());
            finish(Activity.RESULT_CANCELED, result);
        }
    }
}
