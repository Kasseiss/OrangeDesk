namespace OrangeDesk.SessionDirect
{
    using System;
    using System.Collections.Generic;
    using FastOrangeCombined;

    // Never invoke the native route table. The table and all flows are synthetic.
    public static class SessionHarness
    {
        sealed class MemoryTable : ITable
        {
            internal readonly List<RouteSpec> Rows = new List<RouteSpec>();
            internal int Adds, Deletes, Renewals;
            internal bool Reject, Busy, LongLease;
            public RouteSpec[] Read() { return Rows.ToArray(); }
            public uint Add(RouteSpec item, uint seconds)
            {
                if (Reject) return 5010;
                if (seconds != 45 || !item.Prefix.EndsWith("/32") || item.Immortal != 0 ||
                    item.Protocol != 3 || item.Index != 5 || item.Gateway != "192.168.7.1")
                    throw new Exception("Unsafe route request.");
                if (LongLease) { item.CreationLeaseInvalid=true; item.Immortal=1; }
                Rows.Add(item); ++Adds;
                return 0;
            }
            public uint Refresh(RouteSpec item, uint seconds)
            {
                ++Renewals;
                item.ValidLifetime = seconds;
                return 0;
            }
            public uint Delete(RouteSpec item)
            {
                if (Busy) return 5;
                if (!Rows.Remove(item)) throw new Exception("Deleted a row we do not own.");
                ++Deletes;
                return 0;
            }
        }
        static void Check(bool ok, string text)
        {
            if (!ok) throw new Exception("FAIL " + text);
            Console.WriteLine("PASS " + text);
        }
        static Flow Peer(string ip, int pid)
        { return new Flow { Pid=pid, Local="192.168.255.2", Remote=ip }; }
        const string Source = "192.168.7.12";
        public static void Run()
        {
            var table = new MemoryTable();
            var gateway = new RouteSpec { Prefix="0.0.0.0/0", Index=5, Luid=555, Gateway="192.168.7.1" };
            table.Rows.Add(gateway);
            table.Rows.Add(new RouteSpec { Prefix="0.0.0.0/1", Index=15, Luid=333, Gateway="192.168.255.1" });
            table.Rows.Add(new RouteSpec { Prefix="128.0.0.0/1", Index=15, Luid=333, Gateway="192.168.255.1" });
            table.Rows.Add(new RouteSpec { Prefix="1.0.1.40/32", Index=5, Luid=555, Gateway="192.168.7.1" });
            table.Rows.Add(new RouteSpec { Prefix="1.0.1.80/28", Index=15, Luid=333, Gateway="192.168.255.1" });
            var engine = new Engine(new string[]{"1.0.1.0/24","10.0.0.0/8","127.0.0.0/8",
                "169.254.0.0/16","192.168.0.0/16","100.64.0.0/10","198.18.0.0/15",
                "172.16.0.0/12","192.0.2.0/24","224.0.0.0/4","240.0.0.0/4"},table);
            foreach (string ip in new[]{"1.0.2.1","127.0.0.1","10.0.0.1","172.31.1.2","169.254.1.1","100.127.255.254",
                "198.19.1.1","192.0.2.1","192.168.7.2","224.0.0.1","255.255.255.255","::1","01.0.1.2"})
                if (engine.Eligible(ip)) throw new Exception("Unsafe address " + ip);
            Check(engine.Eligible("1.0.1.2"), "domestic public IPv4 only, no special or noncanonical addresses");
            var apps = new int[]{101,103};
            var flows = new Flow[]{Peer("1.0.1.2",101), Peer("1.0.1.2",103), Peer("1.0.1.40",101),
                Peer("1.0.1.83",101), Peer("1.0.1.13",101), Peer("1.0.1.13",202), Peer("1.0.1.99",202),
                Peer("10.0.0.1",103), Peer("8.8.8.8",101)};
            engine.Sync(gateway,"tap",Source,apps,flows,0);
            Check(engine.Count==1 && table.Adds==1 && engine.Conflicts==3 && table.Rows[5].Prefix=="1.0.1.2/32",
                "deduplicated targets, shared endpoints, VPN peer and pre-existing subnet excluded");
            engine.Sync(gateway,"tap",Source,apps,flows,19);
            Check(table.Renewals==1 && table.Adds==1 && engine.DirectFlows==0,"renew own leases and distinguish a TAP flow");
            var direct = Peer("1.0.1.2",101); direct.Local = Source;
            engine.Sync(gateway,"tap",Source,apps,new Flow[]{direct},20);
            Check(engine.DirectFlows==1,"observed physical source counted separately");
            engine.Sync(gateway,"tap",Source,apps,new Flow[]{direct,Peer("1.0.1.2",202)},21);
            Check(engine.Count==0 && table.Deletes==1,"shared destination releases an existing lease");
            engine.Sync(gateway,"tap",Source,apps,flows,22);
            engine.Sync(gateway,"other tap",Source,apps,new Flow[0],23);
            Check(engine.Count==0 && table.Deletes==2,"network change releases and forgets previous targets");
            engine.Sync(gateway,"new",Source,apps,flows,24);
            engine.Sync(gateway,"new",Source,new int[0],new Flow[0],25);
            Check(engine.Count==0,"no signed chat process means no live routes");
            engine.Sync(gateway,"new",Source,apps,new Flow[0],26);
            Check(engine.Count==1,"short reconnect gap can reuse a recent address");
            engine.Sync(gateway,"new",Source,apps,new Flow[0],145);
            Check(engine.Count==0,"stale observations expire");
            table.Reject=true;
            engine.Sync(gateway,"new",Source,apps,flows,146);
            Check(engine.Count==0,"racing route creation is never adopted");
            table.Reject=false;
            engine.Sync(gateway,"new",Source,apps,flows,147);
            int deletes=table.Deletes;
            table.Rows[5]=new RouteSpec { Prefix="1.0.1.2/32", Index=5, Luid=555, Gateway="192.168.7.1", Metric=1, Protocol=3 };
            Check(engine.Clear() && table.Deletes==deletes && table.Rows.Count==6,"leave externally replaced route intact");
            var many = new List<Flow>();
            for (int n=100;n<200;n++) many.Add(Peer("1.0.1."+n,101));
            engine.Sync(gateway,"new",Source,apps,many.ToArray(),150);
            Check(engine.Count==48, "limit active host leases");
            table.Busy = true;
            Check(!engine.Clear() && engine.Count==48,"failed cleanup retains ownership for retry");
            table.Busy = false;
            Check(engine.Clear() && table.Rows.Count==6,"cleanup removes only owned routes");
            var weixin = Peer("43.129.0.1",101); weixin.Established=true;
            var answer = new Flow {Pid=101, Remote=weixin.Remote, Local="", SeedName="long.weixin.qq.com"};
            engine.Sync(gateway,"chat",Source,apps,new Flow[]{answer},200);
            Check(engine.Count==0,"foreign DNS alone never creates a route");
            engine.Sync(gateway,"chat",Source,apps,new Flow[]{weixin},201);
            Check(engine.Count==0,"foreign process endpoint alone never creates a route");
            answer.Pid=103;
            engine.Sync(gateway,"chat",Source,apps,new Flow[]{weixin,answer},202);
            Check(engine.Count==0,"DNS identity must match the signed main process");
            answer.Pid=101; answer.SeedName="szlong.weixin.qq.com";
            engine.Sync(gateway,"chat",Source,apps,new Flow[]{weixin,answer},203);
            Check(engine.Count==0,"other hostnames cannot authorize a foreign IP");
            answer.SeedName="short.weixin.qq.com";
            weixin.Established=false;
            engine.Sync(gateway,"chat",Source,apps,new Flow[]{weixin,answer},204);
            Check(engine.Count==0,"an incomplete TCP connection is insufficient");
            weixin.Established=true;
            engine.Sync(gateway,"chat",Source,apps,new Flow[]{weixin,answer},205);
            Check(engine.Count==1 && table.Rows[6].Prefix=="43.129.0.1/32","exact public service answer plus established main-process flow");
            engine.Sync(gateway,"chat",Source,apps,new Flow[]{answer},206);
            Check(engine.Count==0,"withdraw foreign endpoint immediately when live evidence disappears");
            engine.Sync(gateway,"chat",Source,apps,new Flow[]{weixin,answer,Peer(weixin.Remote,202)},207);
            Check(engine.Count==0,"no shared destination exception");
            weixin.Remote=answer.Remote="10.0.0.8";
            engine.Sync(gateway,"chat",Source,apps,new Flow[]{weixin,answer},208);
            Check(engine.Count==0,"no private IP exception");
            table.LongLease = true;
            bool rejected=false;
            try { engine.Sync(gateway,"next",Source,apps,new Flow[]{Peer("1.0.1.4",101)},153); }
            catch (InvalidOperationException) { rejected=true; }
            Check(rejected && engine.Count==1 && engine.Clear() && table.Rows.Count==6,
                "reject and clean up routes lacking a short lifetime");
        }
    }
}
