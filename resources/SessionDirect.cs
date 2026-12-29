// Compiled together with the existing RouteApi. No service, driver, packet
// inspection or persistent route. All state, including learnt IPs, is per run.
namespace OrangeDesk.SessionDirect
{
    using System;
    using System.Collections.Generic;
    using System.Diagnostics;
    using System.IO;
    using System.Net;
    using System.Net.Sockets;
    using System.Runtime.InteropServices;
    using System.Security.Principal;
    using System.Text;
    using Microsoft.Win32.SafeHandles;
    using FastOrangeCombined;

    public sealed class Flow
    {
        public int Pid;
        public string Local, Remote;
        internal bool Established;
        internal string SeedName;
    }

    public static class Snapshot
    {
        [DllImport("iphlpapi.dll")]
        static extern uint GetExtendedTcpTable(IntPtr buffer, ref int size, bool order,
            int family, int tableClass, int reserved);
        [DllImport("advapi32.dll", SetLastError=true)]
        static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr token);
        [DllImport("kernel32.dll")]
        static extern bool CloseHandle(IntPtr handle);

        public static bool SameUser(Process process)
        {
            IntPtr token;
            using (var current = Process.GetCurrentProcess())
                if (process.SessionId != current.SessionId ||
                    !OpenProcessToken(process.Handle, 8, out token)) return false;
            try
            {
                using (WindowsIdentity owner = new WindowsIdentity(token))
                using (WindowsIdentity self = WindowsIdentity.GetCurrent())
                    return self.User.Equals(owner.User);
            }
            finally { CloseHandle(token); }
        }

        // MIB_TCPTABLE_OWNER_PID. Read connection metadata only, never payloads.
        public static Flow[] Connections()
        {
            int size = 0;
            uint code = GetExtendedTcpTable(IntPtr.Zero, ref size, false, 2, 5, 0);
            for (int pass = 0; code == 122 && pass < 4; ++pass)
            {
                if (size < 4 || size > 16 * 1024 * 1024) break;
                int capacity = size;
                IntPtr data = Marshal.AllocHGlobal(capacity);
                try
                {
                    code = GetExtendedTcpTable(data, ref size, false, 2, 5, 0);
                    if (code == 122) continue;
                    if (code != 0) break;
                    int count = Marshal.ReadInt32(data);
                    if (count < 0 || count > (capacity - 4) / 24)
                        throw new InvalidDataException("Invalid TCP row count.");
                    List<Flow> flows = new List<Flow>();
                    for (int n = 0; n < count; n++)
                    {
                        int offset = 4 + 24 * n;
                        int state = Marshal.ReadInt32(data, offset);
                        if (state != 3 && state != 5) continue; // SYN_SENT / ESTABLISHED
                        flows.Add(new Flow {
                            Pid = Marshal.ReadInt32(data, offset + 20), Established = state == 5,
                            Local = new IPAddress((uint)Marshal.ReadInt32(data, offset + 4)).ToString(),
                            Remote = new IPAddress((uint)Marshal.ReadInt32(data, offset + 12)).ToString()
                        });
                    }
                    return flows.ToArray();
                }
                finally { Marshal.FreeHGlobal(data); }
            }
            throw new InvalidOperationException("Cannot read the Windows TCP table.");
        }
    }

    // The elevated process writes a fixed, non-sensitive status line only.
    // Pin each session directory against rename and reject reparse points and
    // redirected paths. CREATE_NEW rejects links or pre-existing output files.
    public sealed class StatusWriter : IDisposable
    {
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        static extern SafeFileHandle CreateFile(string name, uint access, uint share, IntPtr security,
            uint creation, uint flags, IntPtr template);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
        static extern uint GetFinalPathNameByHandle(SafeFileHandle file, StringBuilder path, uint size, uint flags);
        readonly List<SafeFileHandle> directories = new List<SafeFileHandle>();
        readonly FileStream output;
        public StatusWriter(string session)
        {
            string profile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
            string name = Path.GetFileName(session);
            string expected = Path.Combine(profile, ".OrangeDesk", "network", "sessions", name);
            if (!System.Text.RegularExpressions.Regex.IsMatch(name, @"\A[0-9a-f]{32}\z") ||
                !String.Equals(session, expected, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("Unexpected session folder.");
            try
            {
                string path = profile;
                foreach (string part in new string[] {"", ".OrangeDesk", "network", "sessions", name})
                {
                    if (part != "") path = Path.Combine(path, part);
                    var h = CreateFile(path, 0x80, 3, IntPtr.Zero, 3, 0x02200000, IntPtr.Zero);
                    directories.Add(h);
                    var final = new StringBuilder(1024);
                    if (h.IsInvalid || GetFinalPathNameByHandle(h, final, 1024, 0) == 0 ||
                        !String.Equals(final.ToString(), @"\\?\" + path, StringComparison.OrdinalIgnoreCase) ||
                        (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                        throw new InvalidDataException("Session directory is not local.");
                }
                output = new FileStream(Path.Combine(expected, "session-direct.json"),
                    FileMode.CreateNew, FileAccess.Write, FileShare.Read, 1024, FileOptions.WriteThrough);
            }
            catch { Dispose(); throw; }
        }
        public void Write(string json)
        {
            byte[] text = Encoding.UTF8.GetBytes(json);
            if (text.Length > 512) throw new InvalidDataException("Status too long.");
            byte[] line = new byte[512];
            Buffer.BlockCopy(text, 0, line, 0, text.Length);
            for (int i = text.Length; i < line.Length; i++) line[i] = 32;
            output.Position = 0;
            output.Write(line, 0, line.Length);
            output.Flush();
        }
        public void Dispose()
        {
            if (output != null) output.Dispose();
            foreach (var h in directories) h.Dispose();
            directories.Clear();
        }
    }

    // Resolve only dedicated service names for applications actually running.
    // DNS is asynchronous and uses Windows' existing configuration. An answer
    // is just a candidate. No foreign endpoint is accepted from DNS alone.
    public sealed class ServiceAddresses
    {
        sealed class Query
        {
            public long Started;
            public IPAddress[] Previous;
            public System.Threading.Tasks.Task<IPAddress[]> Task;
        }
        readonly Dictionary<string, Query> entries = new Dictionary<string, Query>();
        string network;
        public Flow[] Read(string identity, int[] weixin, int qq, long now)
        {
            if (identity != network) { entries.Clear(); network = identity; }
            List<Flow> result = new List<Flow>();
            foreach (int mainPid in weixin)
                foreach (string host in new string[] { "long.weixin.qq.com", "short.weixin.qq.com",
                    "szlong.weixin.qq.com", "szshort.weixin.qq.com" })
                    Collect(host, mainPid, now, result);
            if (qq > 0)
                foreach (string host in new string[] { "msf.3g.qq.com", "msfwifi.3g.qq.com" })
                    Collect(host, qq, now, result);
            return result.ToArray();
        }
        void Collect(string host, int pid, long now, List<Flow> result)
        {
            Query entry;
            if (!entries.TryGetValue(host, out entry) || now - entry.Started >= 60)
            {
                // Do not drop confirmed routes between the refresh and its answer.
                var old = entry != null && entry.Task.Status == System.Threading.Tasks.TaskStatus.RanToCompletion
                    ? entry.Task.Result : null;
                try { entries[host] = entry = new Query {Started = now, Task = Dns.GetHostAddressesAsync(host), Previous = old}; }
                catch (SocketException) { return; }
            }
            IPAddress[] answers = entry.Task.Status == System.Threading.Tasks.TaskStatus.RanToCompletion
                ? entry.Task.Result : (!entry.Task.IsCompleted && now - entry.Started <= 4 ? entry.Previous : null);
            if (answers == null) return;
            int count = 0;
            foreach (IPAddress ip in answers)
            {
                if (ip.AddressFamily != AddressFamily.InterNetwork) continue;
                result.Add(new Flow {Pid=pid, Local="", Remote=ip.ToString(), SeedName=host});
                if (++count == 12) break;
            }
        }
    }

    internal interface ITable
    {
        RouteSpec[] Read();
        uint Add(RouteSpec route, uint seconds);
        uint Refresh(RouteSpec route, uint seconds);
        uint Delete(RouteSpec route);
    }
    internal sealed class WindowsTable : ITable
    {
        public RouteSpec[] Read() { return RouteApi.Read(); }
        public uint Add(RouteSpec row, uint seconds) { return RouteApi.Create(row, seconds); }
        public uint Refresh(RouteSpec row, uint seconds) { return RouteApi.Renew(row, seconds); }
        public uint Delete(RouteSpec row) { return RouteApi.Remove(row); }
    }

    public sealed class Engine
    {
        const uint Lease = 45;
        const int Limit = 48, KeepSeconds = 120;
        readonly uint metric;
        readonly ITable table;
        readonly HashSet<uint>[] domestic = new HashSet<uint>[33];
        readonly Dictionary<string, long> seen = new Dictionary<string, long>();
        readonly Dictionary<string, long> renewed = new Dictionary<string, long>();
        readonly Dictionary<string, RouteSpec> owned = new Dictionary<string, RouteSpec>();
        string network;
        public int Count { get { return owned.Count; } }
        public int DirectFlows { get; private set; }
        public int Conflicts { get; private set; }

        public Engine(string[] ranges) : this(ranges, new WindowsTable()) {}
        internal Engine(string[] ranges, ITable store)
        {
            table = store;
            metric = 32000u + BitConverter.ToUInt16(Guid.NewGuid().ToByteArray(), 0) % 30000u;
            foreach (string range in ranges)
            {
                string line = range.Trim();
                if (line.Length == 0 || line[0] == '#') continue;
                string[] parts = line.Split('/');
                int length;
                uint ip;
                if (parts.Length != 2 || !Int32.TryParse(parts[1], out length) ||
                    length < 2 || length > 32 || !Number(parts[0], out ip))
                    throw new InvalidDataException("Invalid domestic address list.");
                if (domestic[length] == null) domestic[length] = new HashSet<uint>();
                domestic[length].Add(ip >> (32 - length));
            }
        }

        static bool Number(string value, out uint number)
        {
            IPAddress ip;
            number = 0;
            if (!IPAddress.TryParse(value, out ip) || ip.AddressFamily != AddressFamily.InterNetwork ||
                value != ip.ToString()) return false;
            var b = ip.GetAddressBytes();
            number = (uint)b[0] << 24 | (uint)b[1] << 16 | (uint)b[2] << 8 | b[3];
            return true;
        }

        static bool Public(string address, out uint ip)
        {
            if (!Number(address, out ip)) return false;
            // Never route special IPv4 space, irrespective of the country data.
            uint a = ip >> 24, ab = ip >> 16, abc = ip >> 8;
            if (a == 0 || a == 10 || a == 127 || a >= 224 || (ip >> 22) == 0x191 ||
                ab == 0xA9FE || (ip >> 20) == 0xAC1 || ab == 0xC0A8 ||
                abc == 0xC00000 || abc == 0xC00002 || abc == 0xC05863 ||
                abc == 0xC01FC4 || abc == 0xC034C1 || abc == 0xC0AF30 ||
                (ip >> 17) == 0x6309 || abc == 0xC63364 || abc == 0xCB0071) return false;
            return true;
        }

        public bool Eligible(string address)
        {
            uint ip;
            if (!Public(address, out ip)) return false;
            for (int n = 2; n <= 32; ++n)
                if (domestic[n] != null && domestic[n].Contains(ip >> (32 - n))) return true;
            return false;
        }

        // Respect all more-specific existing routes (including the VPN's own
        // server /32). Exempt only rows we actually created in this session.
        bool Blocked(string address, RouteSpec[] rows, RouteSpec ours)
        {
            uint ip;
            if (!Number(address, out ip)) return true;
            foreach (RouteSpec row in rows)
            {
                if (ours != null && row.Key == ours.Key && row.Immortal == 0 &&
                    row.ValidLifetime <= Lease) continue;
                string[] p = row.Prefix.Split('/');
                int bits;
                uint other;
                if (p.Length != 2 || !Int32.TryParse(p[1], out bits) || bits > 32 || bits < 0 ||
                    !Number(p[0], out other)) return true;
                if (bits >= 2 && ip >> (32 - bits) == other >> (32 - bits)) return true;
            }
            return false;
        }

        static bool Present(RouteSpec expected, RouteSpec[] rows)
        {
            foreach (var row in rows)
                if (row.Key == expected.Key && row.Immortal == 0 &&
                    row.ValidLifetime > 0 && row.ValidLifetime <= Lease) return true;
            return false;
        }
        static bool Released(uint code)
        {
            return code == 0 || code == 1168 || code == 2 || code == RouteApi.OwnershipChanged;
        }
        void Forget(string address) { owned.Remove(address); renewed.Remove(address); }
        bool Drop(string address)
        {
            RouteSpec route = owned[address];
            // RouteApi.Delete performs a second native ownership check.
            RouteSpec[] rows = table.Read();
            if (!route.CreationLeaseInvalid && !Present(route, rows)) { Forget(address); return true; }
            if (!Released(table.Delete(route))) return false;
            Forget(address);
            return true;
        }
        public bool Clear()
        {
            foreach (var address in new List<string>(owned.Keys))
                try { Drop(address); } catch { /* retry on next cleanup pass */ }
            seen.Clear();
            renewed.Clear();
            network = null;
            DirectFlows = Conflicts = 0;
            return Count == 0;
        }

        // Only the caller's native snapshots produce destinations. Never
        // accept destinations, interface indices, or gateways from a file.
        public void Sync(RouteSpec target, string networkId, string local, int[] pids,
                         Flow[] flows, long now)
        {
            if (target.Prefix != "0.0.0.0/0" || target.Index == 0 || target.Luid == 0 ||
                target.Gateway == "0.0.0.0" || String.IsNullOrEmpty(networkId))
                throw new InvalidOperationException("Missing physical gateway.");
            string current = target.Key + "|" + local + "|" + networkId;
            if (network != current && !Clear()) throw new InvalidOperationException("Cleanup pending.");
            network = current;
            var selected = new HashSet<int>(pids);
            var other = new HashSet<string>();
            // Only ServiceAddresses can produce these names. Their PID is the
            // verified Weixin/WeChat main process, never QQ or WeChatAppEx.
            var weixin = new HashSet<string>();
            var confirmed = new HashSet<string>();
            foreach (var seed in flows)
                if (selected.Contains(seed.Pid) &&
                    (seed.SeedName == "long.weixin.qq.com" || seed.SeedName == "short.weixin.qq.com"))
                    weixin.Add(seed.Pid + "|" + seed.Remote);
            DirectFlows = Conflicts = 0;
            foreach (var connection in flows)
            {
                if (!selected.Contains(connection.Pid)) { other.Add(connection.Remote); continue; }
                if (connection.Remote == local || connection.Remote == target.Gateway) continue;
                if (!Eligible(connection.Remote))
                {
                    uint numeric;
                    if (connection.SeedName != null || !connection.Established ||
                        !weixin.Contains(connection.Pid + "|" + connection.Remote) ||
                        !Public(connection.Remote, out numeric)) continue;
                    confirmed.Add(connection.Remote);
                }
                if (seen.ContainsKey(connection.Remote) || seen.Count < 256) seen[connection.Remote] = now;
                if (connection.Local == local) DirectFlows++;
            }
            var rows = table.Read();
            var candidates = new List<string>();
            foreach (var address in new List<string>(seen.Keys))
            {
                // The foreign exception never inherits the domestic reconnect
                // grace period: both proofs must be present on every cycle.
                if (now - seen[address] >= KeepSeconds ||
                    (!confirmed.Contains(address) && !Eligible(address))) { seen.Remove(address); continue; }
                if (selected.Count == 0) continue;
                RouteSpec mine;
                owned.TryGetValue(address, out mine);
                if (other.Contains(address) || Blocked(address, rows, mine))
                {
                    // Require a fresh app observation after a collision.
                    seen.Remove(address);
                    Conflicts++;
                    continue;
                }
                candidates.Add(address);
            }
            candidates.Sort(delegate(string a, string b) {
                int age = seen[b].CompareTo(seen[a]);
                return age != 0 ? age : String.CompareOrdinal(a, b);
            });
            if (candidates.Count > Limit) candidates.RemoveRange(Limit, candidates.Count - Limit);
            foreach (var address in new List<string>(owned.Keys))
            {
                var mine = owned[address];
                if (!Present(mine, rows)) { Forget(address); continue; }
                if (!candidates.Contains(address))
                {
                    if (!Drop(address)) throw new InvalidOperationException("Cleanup failed.");
                    continue;
                }
                foreach (var row in rows)
                    if (row.Key == mine.Key && (row.ValidLifetime <= Lease / 2 || now - renewed[address] >= 18))
                    {
                        uint code = table.Refresh(mine, Lease);
                        if (code == RouteApi.OwnershipChanged || code == 1168 || code == 2) Forget(address);
                        else if (code != 0) throw new InvalidOperationException("Lease renewal failed.");
                        else renewed[address] = now;
                        break;
                    }
            }
            foreach (var address in candidates)
            {
                if (owned.ContainsKey(address)) continue;
                var fresh = table.Read();
                bool same = false;
                foreach (var row in fresh) if (row.Key == target.Key) { same = true; break; }
                if (!same || Blocked(address, fresh, null)) continue;
                var desired = new RouteSpec { Prefix = address + "/32", Index = target.Index,
                    Luid = target.Luid, Gateway = target.Gateway, Metric = metric, Protocol = 3,
                    Immortal = 0, ValidLifetime = Lease };
                uint code = table.Add(desired, Lease);
                if (code == 5010 || code == 183) continue; // someone else created it
                if (code != 0) throw new InvalidOperationException("Route creation failed.");
                owned.Add(address, desired);
                renewed[address] = now;
                if (desired.CreationLeaseInvalid || !Present(desired, table.Read()))
                    throw new InvalidOperationException("Short lease not acknowledged.");
            }
        }
    }
}
