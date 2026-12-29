#requires -Version 5.1
$ErrorActionPreference='Stop'
# Network-independent. All packets (including the simulated failure) use loopback.
$bridge=[IO.File]::ReadAllText((Join-Path (Split-Path -Parent $PSScriptRoot) '源码\DomainBridge.cs'))
$harness=@"
namespace FastOrangeCombined.Tests
{
    using System;
    using System.Net;
    using System.Net.Sockets;
    using System.Reflection;
    using System.Collections;
    using System.Text;
    using System.Threading.Tasks;

    public static class CompanionRoutes
    {
        private static int checks;
        private static void Check(bool ok, string message)
        {
            if (!ok) throw new Exception(message);
            checks++; Console.WriteLine("PASS " + message);
        }
        private static bool FileRoute(DomainPolicy policy, string host, int port, bool tunnel)
        {
            bool vpn; string mode;
            bool direct = policy.SelectRoute(host, out mode, out vpn);
            return vpn && !direct && DomainPolicy.TryDownloadDirect(host, port, tunnel, mode);
        }

        private static void CachedFailure(BridgeServer server, string host)
        {
            // Supply a loopback DNS answer via the private cache. The public-IP
            // filter skips TLS, then the missing VPN must reject before DNS.
            const BindingFlags flags = BindingFlags.Instance | BindingFlags.NonPublic;
            object resolver = typeof(BridgeServer).GetField("resolver", flags).GetValue(server);
            IDictionary cache = (IDictionary)resolver.GetType().GetField("cache", flags).GetValue(resolver);
            Type entryType = resolver.GetType().GetNestedType("CacheEntry", BindingFlags.NonPublic);
            object entry = Activator.CreateInstance(entryType, true);
            entryType.GetField("Addresses", flags).SetValue(entry, new IPAddress[] { IPAddress.Loopback });
            entryType.GetField("Expires", flags).SetValue(entry, DateTime.UtcNow.AddSeconds(30));
            cache["42/" + host] = entry;
            using (TcpClient client = new TcpClient("127.0.0.1", server.Port))
            {
                client.ReceiveTimeout = 5000;
                NetworkStream stream = client.GetStream();
                byte[] bytes = Encoding.ASCII.GetBytes("CONNECT " + host + ":443 HTTP/1.1\r\n\r\nopaque-test-data");
                stream.Write(bytes, 0, bytes.Length);
                string response = new System.IO.StreamReader(stream).ReadToEnd();
                Check(response.StartsWith("HTTP/1.1 503") && response.Contains("vpn-not-ready") &&
                    !response.Contains("200 Connection Established") && server.DirectCount == 0 && server.VpnCount == 0,
                    "failed download trial rejects stale VPN before CONNECT success");
            }
        }

        public static void Run()
        {
            DomainPolicy policy = new DomainPolicy("openai.com\nwww.bing.com", "127.0.0.0/8");
            foreach (string name in new string[] { "www.bing.com", "bing.com", "auth.openai.com", "chatgpt.com",
                    "api.openai.com", "files.oaiusercontent.com", "web-sandbox.oaiusercontent.com" })
                Check(!policy.IsDirect(name) && policy.IsForcedVpn(name) && !FileRoute(policy, name, 443, true), "VPN " + name);
            foreach (string name in new string[] { "cn.bing.com", "geo.prod.do.dsp.mp.microsoft.com",
                    "tlu.dl.delivery.mp.microsoft.com", "fe3cr.delivery.mp.microsoft.com", "storeedgefd.dsx.mp.microsoft.com",
                    "licensing.mp.microsoft.com", "licensing.md.mp.microsoft.com", "3.au.download.windowsupdate.com" })
                Check(policy.IsDirect(name) && !policy.IsForcedVpn(name), "DIRECT " + name);
            foreach (string name in new string[] { "other.bing.com", "teams.microsoft.com", "mp.microsoft.com",
                    "nondelivery.mp.microsoft.com", "delivery.mp.microsoft.com.invalid" })
                Check(!policy.IsDirect(name), "no broad direct match " + name);
            foreach (string name in new string[] { "cdn.openai.com", "sdmntprnortheu.oaiusercontent.com",
                    "sdmntpreastus3.oaiusercontent.com" })
                Check(FileRoute(policy, name, 443, true) && !FileRoute(policy, name, 80, true) &&
                    !FileRoute(policy, name, 443, false), "only CONNECT 443 trial " + name);
            foreach (string name in new string[] { "cdn.platform.openai.com", "cdn.openai.com.invalid",
                    "sdmntpr.oaiusercontent.com", "sdmntpr-a.oaiusercontent.com", "x.sdmntprqa.oaiusercontent.com",
                    "sdmntprqa.oaiusercontent.com.invalid", "cdn.oaistatic.com" })
                Check(!FileRoute(policy, name, 443, true), "no download trial " + name);
            policy.SetOverrides(new string[] {"openai.com", "oaiusercontent.com", "www.bing.com", "cn.bing.com", "delivery.mp.microsoft.com"},
                new string[] {"direct","vpn","direct","vpn","vpn"}, new bool[] {true,true,false,false,true});
            Check(policy.IsDirect("cdn.openai.com") && !FileRoute(policy, "cdn.openai.com", 443, true) &&
                  !FileRoute(policy, "sdmntprqa.oaiusercontent.com", 443, true) && policy.IsDirect("www.bing.com") &&
                  policy.IsForcedVpn("cn.bing.com") && policy.IsForcedVpn("tlu.dl.delivery.mp.microsoft.com"),
                  "manual overrides take precedence in both directions");
            int count = 0;
            TaskCompletionSource<bool> answer = new TaskCompletionSource<bool>();
            BridgeServer.DownloadProbe probe = new BridgeServer.DownloadProbe(delegate { count++; return answer.Task; });
            IPAddress address = IPAddress.Parse("150.171.110.133");
            string host = "cdn.openai.com";
            Task<bool> first = probe.Check(host, 5, address);
            Task<bool> second = probe.Check(host, 5, address);
            Check(first == second && count == 1, "deduplicate in-flight TLS probes");
            answer.SetResult(true);
            Check(probe.Check(host, 5, address).Result && count == 1, "cache verified destination");
            probe.Check(host, 6, address); probe.Check(host, 5, IPAddress.Parse("150.171.110.134"));
            probe.Check("sdmntpreu.oaiusercontent.com", 5, address);
            Check(count == 4, "isolate by hostname, interface, IP");
            probe.Clear(); probe.Check(host, 5, address);
            Check(count == 5, "clear cache on network change");
            Check(BridgeServer.DownloadProbe.IsPublic(address) &&
                !BridgeServer.DownloadProbe.IsPublic(IPAddress.Loopback) &&
                !BridgeServer.DownloadProbe.IsPublic(IPAddress.Parse("192.168.1.1")) &&
                !BridgeServer.DownloadProbe.IsPublic(IPAddress.Parse("169.254.169.254")), "no private download probes");
            using (BridgeServer server = new BridgeServer(new DomainPolicy("", ""), "testcompanionroutes"))
            {
                server.Start();
                server.Configure(42, false);
                CachedFailure(server, host);
            }
            Console.WriteLine("ALL " + checks + " COMPANION ROUTE CHECKS PASSED");
        }
    }
}
"@
Add-Type -TypeDefinition ($bridge+[Environment]::NewLine+$harness)
[FastOrangeCombined.Tests.CompanionRoutes]::Run()
