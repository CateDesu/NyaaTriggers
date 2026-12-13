// Args: configuration directory, then --serve and pack paths, or a pack and optional log line.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Threading;
using System.Windows.Forms;
using System.Xml.Serialization;
using Triggernometry;

static class Program
{
    // Keep Unicode compact for the bridge's line limit.
    static readonly JsonSerializerOptions jsonOptions = new JsonSerializerOptions {
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping
    };
    static volatile bool crashed = false;
    static volatile string crashMsg = null;
    static volatile int calloutCount = 0;
    static RealPlugin plug;
    static string currentZone = "";
    static readonly object combatLock = new object();
    static readonly Stopwatch encounterClock = new Stopwatch();
    static bool inCombat;
    static readonly object temporaryConfigCleanupLock = new object();
    static bool temporaryConfigCleanupStarted;

    static readonly Dictionary<string, Triggernometry.Action> _calloutActions = new Dictionary<string, Triggernometry.Action>();
    static readonly Dictionary<Triggernometry.Action, string> _calloutIds = new Dictionary<Triggernometry.Action, string>();
    static readonly Dictionary<string, string> _calloutOriginal = new Dictionary<string, string>();
    static readonly Dictionary<string, string> _calloutOverride = new Dictionary<string, string>();
    static readonly Dictionary<string, string> _displayOverride = new Dictionary<string, string>();
    static readonly string displaySeparator = "\u001e" + Guid.NewGuid().ToString("N") + "\u001f";
    static readonly HashSet<string> _calloutDisabled = new HashSet<string>();
    static readonly object _coLock = new object();

    [STAThread]
    static void Main(string[] args)
    {
        AppDomain.CurrentDomain.UnhandledException += (s, e) => { crashed = true; crashMsg = Convert.ToString(e.ExceptionObject); Err("[FATAL] " + crashMsg); };
        Application.ThreadException += (s, e) => { crashed = true; crashMsg = Convert.ToString(e.Exception); Err("[FATAL/UI] " + crashMsg); };
        try { var u8 = new System.Text.UTF8Encoding(false); Console.InputEncoding = u8; Console.OutputEncoding = u8; }
        catch (Exception ex) { Err("[host] set UTF-8 console: " + ex.Message); }
        try { Application.EnableVisualStyles(); } catch (Exception ex) { Err("[host] EnableVisualStyles: " + ex.Message); }

        if (args.Length > 0 && args[0].Length > 0)
        {
            Run(args, args[0]);
            return;
        }

        string cfgDir = TemporaryConfigPath();
        // Environment.Exit skips Main's finally block.
        AppDomain.CurrentDomain.ProcessExit += (s, e) => RemoveTemporaryConfig(cfgDir);
        try { Run(args, cfgDir); }
        finally { RemoveTemporaryConfig(cfgDir); }
    }

    static string TemporaryConfigPath()
    {
        // A shared fallback lets another user preseed the configuration file.
        string tempRoot = Path.GetFullPath(Path.GetTempPath());
        string candidate = Path.GetFullPath(Path.Combine(tempRoot, "nyaa-triggernometry-" + Guid.NewGuid().ToString("N")));
        if (!string.Equals(
            Path.GetDirectoryName(candidate).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar),
            tempRoot.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar),
            StringComparison.Ordinal))
            throw new IOException("Temporary configuration must stay inside the temporary directory.");
        return candidate;
    }

    static void RemoveTemporaryConfig(string directory)
    {
        // Wait for cleanup before exit without reclaiming a recreated path.
        lock (temporaryConfigCleanupLock)
        {
            if (temporaryConfigCleanupStarted) return;
            temporaryConfigCleanupStarted = true;
            try { Directory.Delete(directory, true); }
            catch (DirectoryNotFoundException) { }
            catch (Exception ex) { Err("[host] temporary config cleanup: " + ex.Message); }
        }
    }

    static void Run(string[] args, string cfgDir)
    {
        bool serve = Array.IndexOf(args, "--serve") >= 0;
        var packPaths = new List<string>();
        string testLine = "00|2026-06-27T12:00:00.0000000+00:00|0839|Spike|SPIKETEST please call|0000abcd";
        for (int i = 1; i < args.Length; i++)
        {
            if (args[i] == "--serve") continue;
            if (args[i].EndsWith(".xml", StringComparison.OrdinalIgnoreCase)) packPaths.Add(args[i]);
            else testLine = args[i];
        }
        Directory.CreateDirectory(cfgDir);
        const string pluginName = "Triggernometry";
        string engineDir = AppDomain.CurrentDomain.BaseDirectory;
        Err("[host] mode=" + (serve ? "SERVE" : "TEST") + " cfgDir=" + cfgDir + " packs=" + packPaths.Count);

        BuildConfig(Path.Combine(cfgDir, pluginName + ".config.xml"), packPaths);

        Form mainform = new Form { ShowInTaskbar = false, FormBorderStyle = FormBorderStyle.None };
        mainform.Load += (s, e) => ((Form)s).Visible = false;
        var _h = mainform.Handle; mainform.CreateControl();
        Form tabHost = new Form { ShowInTaskbar = false, FormBorderStyle = FormBorderStyle.None };
        TabControl tc = new TabControl(); tabHost.Controls.Add(tc);
        TabPage tp = new TabPage("Triggernometry"); tc.TabPages.Add(tp);
        var _h2 = tabHost.Handle; tabHost.CreateControl();

        RealPlugin.ResetPlugin();
        plug = RealPlugin.plug;
        plug.mainform = mainform;
        plug.pluginName = pluginName;
        plug.path = cfgDir;
        plug.pluginPath = engineDir;

        RealPlugin.InstanceHook    = (n, t) => CombatantBridge.Instance();
        plug.ActInitedHook         = () => true;
        plug.InCombatHook          = InCombat;
        plug.CurrentZoneHook       = () => currentZone;
        plug.ActiveEncounterHook   = () => "";
        plug.LastEncounterHook     = () => "";
        plug.EncounterDurationHook  = EncounterDuration;
        plug.TtsPlaybackHook       = value => EmitCallout(value, null);
        plug.TtsActionPlaybackHook = EmitCallout;
        plug.SoundPlaybackHook     = (file, vol) => Out("{\"t\":\"sound\",\"file\":" + J(file) + ",\"volume\":" + vol + "}");
        plug.SetCombatStateHook    = SetCombatState;
        plug.LogAllNetworkHook     = b => { };
        plug.UseDeucalionHook      = b => { };
        plug.ACTEncounterLogHook   = m => { };
        plug.CornerShowHook        = () => { };
        plug.CornerHideHook        = () => { };

        if (!serve)
            CombatantBridge.SetSnapshot(0x10001234u, new[] {
                new FakeCombatant { ID = 0x10001234u, Name = "Spike Player", PartyType = 1, Job = 19,
                                    CurrentHP = 50000, MaxHP = 50000, Level = 100, PosX = 12.5f, PosY = 7.25f, PosZ = 0f, Heading = 1.5f } });

        Err("[host] calling InitPlugin...");
        var statusLabel = new Label();
        Exception initEx = null;
        try { plug.InitPlugin(tp, statusLabel); }
        catch (Exception ex) { initEx = ex; Err("[host] InitPlugin THREW: " + ex); }
        bool initOk = ReadIsInitialized(plug) && initEx == null;
        Err("[host] isInitialized=" + initOk + "  status='" + statusLabel.Text + "'  registeredTriggers=" + ReadTriggerCount(plug));
        var logTimer = new System.Windows.Forms.Timer { Interval = 500 };
        logTimer.Tick += (s, e) => FlushEngineErrors();
        logTimer.Start();
        FlushEngineErrors();

        if (!initOk)
        {
            EmitStatus(false, "init failed: " + statusLabel.Text);
            Environment.Exit(2);
        }
        EmitStatus(true, "ready");
        BuildAndEmitInventory();

        if (serve) RunServer();
        else RunTest(packPaths.Count > 0, testLine);
    }

    static void RunServer()
    {
        var reader = new Thread(() =>
        {
            try
            {
                string line;
                while ((line = Console.In.ReadLine()) != null)
                {
                    if (line.Length == 0) continue;
                    try { Dispatch(line); }
                    catch (Exception ex) { Err("[host] dispatch error: " + ex.Message + " on: " + Truncate(line, 200)); }
                }
            }
            catch (Exception ex) { Err("[host] stdin loop ended: " + ex.Message); }
            finally
            {
                // Exit on stdin EOF because foreground engine threads would keep the host alive.
                FlushEngineErrors();
                EmitStatus(false, "stopped");
                try { Application.Exit(); } catch { }
                Environment.Exit(0);
            }
        }) { IsBackground = true, Name = "stdin-reader" };
        reader.Start();
        Err("[host] server ready; reading IINACT messages on stdin");
        Application.Run();
    }

    static void Dispatch(string json)
    {
        using (var doc = JsonDocument.Parse(json))
        {
            JsonElement root = doc.RootElement, el;
            string t = root.TryGetProperty("t", out el) ? el.GetString() : null;
            switch (t)
            {
                case "combat":
                    if (root.TryGetProperty("active", out el) &&
                        (el.ValueKind == JsonValueKind.True || el.ValueKind == JsonValueKind.False))
                        SetCombatState(el.GetBoolean());
                    break;
                case "log":
                    if (root.TryGetProperty("line", out el))
                    {
                        string raw = el.GetString() ?? "";
                        if (raw.Length == 0) return;
                        if (raw.StartsWith("01|"))
                        {
                            var f = raw.Split(new[] { '|' });
                            if (f.Length > 3)
                            {
                                currentZone = f[3];
                                uint zoneId;
                                uint.TryParse(f[2], System.Globalization.NumberStyles.HexNumber,
                                              System.Globalization.CultureInfo.InvariantCulture, out zoneId);
                                CombatantBridge.RaiseZoneChanged(zoneId, currentZone);
                            }
                        }
                        else if (raw.StartsWith("02|"))
                        {
                            var f = raw.Split(new[] { '|' });
                            uint playerId;
                            if (f.Length > 3 && uint.TryParse(f[2],
                                    System.Globalization.NumberStyles.HexNumber,
                                    System.Globalization.CultureInfo.InvariantCulture, out playerId)
                                    && playerId >= 0x10000000 && playerId < 0x11000000)
                                CombatantBridge.SetPlayerId(playerId);
                        }
                        FeedLog(raw, currentZone);
                    }
                    break;
                case "zone":
                    if (root.TryGetProperty("name", out el)) currentZone = el.GetString() ?? "";
                    CombatantBridge.RaiseZoneChanged(JU(root, "id"), currentZone);
                    break;
                case "combatants":
                    uint me = JU(root, "me");
                    var list = new List<FakeCombatant>();
                    if (root.TryGetProperty("list", out el) && el.ValueKind == JsonValueKind.Array)
                        foreach (var c in el.EnumerateArray()) list.Add(ParseCombatant(c));
                    CombatantBridge.SetSnapshot(me, list.ToArray());
                    break;
                case "player":
                    CombatantBridge.SetPlayerId(JU(root, "id"));
                    break;
                case "endpoint":
                    if (root.TryGetProperty("body", out el) && el.ValueKind == JsonValueKind.String)
                        plug.EndpointReceive(el.GetString());
                    break;
                case "set_callout":   // Null text restores the default.
                case "set_display_text":
                    {
                        string id = root.TryGetProperty("id", out el) ? el.GetString() : null;
                        if (id != null)
                        {
                            string txt = root.TryGetProperty("text", out var te2) && te2.ValueKind == JsonValueKind.String ? te2.GetString() : null;
                            lock (_coLock)
                            {
                                var edits = t == "set_display_text" ? _displayOverride : _calloutOverride;
                                if (txt == null) edits.Remove(id); else edits[id] = txt;
                            }
                            ApplyCallout(id);
                        }
                    }
                    break;
                case "set_disabled":  // Replace the full disabled set.
                    {
                        var ids = new HashSet<string>();
                        if (root.TryGetProperty("ids", out el) && el.ValueKind == JsonValueKind.Array)
                            foreach (var x in el.EnumerateArray()) { var s = x.GetString(); if (s != null) ids.Add(s); }
                        List<string> all;
                        lock (_coLock) { all = new List<string>(_calloutActions.Keys); _calloutDisabled.Clear(); foreach (var i in ids) _calloutDisabled.Add(i); }
                        foreach (var i in all) ApplyCallout(i);
                    }
                    break;
                case "ping": Out("{\"t\":\"pong\"}"); break;
                default: break;
            }
        }
    }

    static void FeedLog(string raw, string zone)
    {
        if (raw.StartsWith("260|"))
        {
            var fields = raw.Split('|');
            if (fields.Length > 3 && (fields[2] == "0" || fields[2] == "1"))
                SetCombatState(fields[2] == "1");
        }
        // ACT log triggers need formatted lines. Network triggers need the original wire line.
        plug.BeforeLogLineRead(false, raw, zone);
        plug.OnLogLineRead(false, ActLogLine.Format(raw), zone);
    }

    static void SetCombatState(bool active)
    {
        lock (combatLock)
        {
            if (active == inCombat) return;
            inCombat = active;
            if (active) encounterClock.Restart();
            else encounterClock.Reset();
        }
    }

    static bool InCombat()
    {
        lock (combatLock) return inCombat;
    }

    static double EncounterDuration()
    {
        lock (combatLock) return encounterClock.Elapsed.TotalSeconds;
    }

    static uint JU(JsonElement c, string k) { JsonElement v; uint n; return (c.TryGetProperty(k, out v) && v.ValueKind == JsonValueKind.Number && v.TryGetUInt32(out n)) ? n : 0u; }
    static float JF(JsonElement c, string k) { JsonElement v; float n; return (c.TryGetProperty(k, out v) && v.ValueKind == JsonValueKind.Number && v.TryGetSingle(out n)) ? n : 0f; }
    static byte JB(JsonElement c, string k) { return (byte)Math.Min(JU(c, k), 255u); }
    static string JS(JsonElement c, string k) { JsonElement v; return c.TryGetProperty(k, out v) ? (v.GetString() ?? "") : ""; }

    static void BuildAndEmitInventory()
    {
        var entries = new List<object>();
        try
        {
            var fi = typeof(RealPlugin).GetField("Triggers", BindingFlags.NonPublic | BindingFlags.Instance);
            var triggers = fi != null ? fi.GetValue(plug) as System.Collections.IEnumerable : null;
            var parentProp = typeof(Triggernometry.Trigger).GetProperty("Parent", BindingFlags.NonPublic | BindingFlags.Instance);
            if (triggers != null)
                foreach (Triggernometry.Trigger t in triggers)
                {
                    if (t == null || t.Actions == null) continue;
                    string fight = "";
                    try { var fo = parentProp != null ? parentProp.GetValue(t) as Triggernometry.Folder : null; if (fo != null) fight = fo.Name ?? ""; } catch { }
                    AddSpeechInventory(t, t.Actions, fight, "", entries);
                }
        }
        catch (Exception ex) { Err("[host] inventory build error: " + ex.Message); }
        Out(JsonSerializer.Serialize(new {t = "inventory", triggers = entries}, jsonOptions));
    }

    static void AddSpeechInventory(Triggernometry.Trigger trigger, List<Triggernometry.Action> actions,
                                   string fight, string path, List<object> entries)
    {
        int index = 0;
        for (int position = 0; position < actions.Count; position++)
        {
            var action = actions[position];
            if (action == null) continue;
            string text = action.UseTTSTextExpression;
            if (action.ActionType == "UseTTS" && !string.IsNullOrEmpty(text))
            {
                // Keep the existing top-level speech indexes.
                string suffix = path.Length == 0 ? index.ToString() : "loop:" + path + position;
                string id = trigger.Id.ToString() + "#" + suffix;
                lock (_coLock)
                {
                    if (_calloutActions.TryGetValue(id, out var previous)) _calloutIds.Remove(previous);
                    _calloutActions[id] = action;
                    _calloutIds[action] = id;
                    if (!_calloutOriginal.ContainsKey(id)) _calloutOriginal[id] = text;
                }
                entries.Add(new {id = id, name = trigger.Name ?? "", fight = fight, text = text});
                index++;
            }
            if (action.LoopActions != null)
                AddSpeechInventory(trigger, action.LoopActions, fight, path + position + ".", entries);
        }
    }

    static void ApplyCallout(string id)
    {
        Triggernometry.Action a; string val;
        lock (_coLock)
        {
            if (!_calloutActions.TryGetValue(id, out a)) return;
            if (_calloutDisabled.Contains(id)) val = "";
            else if (!_calloutOverride.TryGetValue(id, out val))
                val = _calloutOriginal.TryGetValue(id, out var o) ? o : null;
            // Evaluate both templates in the same native action context before splitting playback.
            if (!_calloutDisabled.Contains(id) && _displayOverride.TryGetValue(id, out var display))
                val = displaySeparator + val + displaySeparator + display;
        }
        try { a.UseTTSTextExpression = val ?? ""; } catch (Exception ex) { Err("[host] ApplyCallout: " + ex.Message); }
    }

    static void EmitCallout(string value, Triggernometry.Action action)
    {
        if (string.IsNullOrWhiteSpace(value)) return;
        string speech = value, display = value;
        if (value.StartsWith(displaySeparator, StringComparison.Ordinal))
        {
            int end = value.IndexOf(displaySeparator, displaySeparator.Length, StringComparison.Ordinal);
            if (end >= 0)
            {
                speech = value.Substring(displaySeparator.Length, end - displaySeparator.Length);
                display = value.Substring(end + displaySeparator.Length);
            }
        }
        string id = null;
        if (action != null)
            lock (_coLock) { _calloutIds.TryGetValue(action, out id); }
        Interlocked.Increment(ref calloutCount);
        Out(JsonSerializer.Serialize(new { t = "callout", tts = speech, text = display, id = id }, jsonOptions));
    }

    static FakeCombatant ParseCombatant(JsonElement c)
    {
        return new FakeCombatant
        {
            ID = JU(c, "id"), Name = JS(c, "name"), Job = JB(c, "job"), Level = JB(c, "level"), PartyType = JB(c, "party"),
            CurrentHP = JU(c, "hp"), MaxHP = JU(c, "maxhp"), CurrentMP = JU(c, "mp"), MaxMP = JU(c, "maxmp"),
            PosX = JF(c, "x"), PosY = JF(c, "y"), PosZ = JF(c, "z"), Heading = JF(c, "h"),
            TargetID = JU(c, "targetid"), OwnerID = JU(c, "ownerid"), BNpcID = JU(c, "bnpcid"), BNpcNameID = JU(c, "bnpcnameid"),
            WorldID = JU(c, "worldid"), CurrentWorldID = JU(c, "worldid"), WorldName = JS(c, "worldname"),
            IsCasting = JU(c, "castid") > 0, CastBuffID = JU(c, "castid"), CastTargetID = JU(c, "casttargetid"),
            CastDurationCurrent = JF(c, "casttime"), CastDurationMax = JF(c, "maxcasttime"),
            EffectiveDistance = JB(c, "distance"),
        };
    }

    static void RunTest(bool feed, string testLine)
    {
        if (feed)
        {
            var feeder = new Thread(() =>
            {
                Thread.Sleep(1500);
                Err("[host] feeding: " + testLine);
                try { FeedLog(testLine, "SpikeZone"); }
                catch (Exception ex) { Err("[host] feed ex: " + ex); }
            }) { IsBackground = true };
            feeder.Start();
        }
        var timer = new System.Windows.Forms.Timer { Interval = feed ? 6000 : 3000 };
        timer.Tick += (s, e) => { timer.Stop(); Application.Exit(); };
        timer.Start();
        Application.Run();
        try { var sv = Triggernometry.Interpreter.StaticHelpers.GetScalarVariable(false, "spikevar");
              if (!string.IsNullOrEmpty(sv)) Err("[host] script var spikevar='" + sv + "'"); } catch { }
        Err("[host] RESULT callouts=" + calloutCount + " crashed=" + crashed);
        Err("[host] " + (calloutCount > 0 && !crashed ? "CALLOUT: PASS" : "CALLOUT: FAIL"));
        Environment.Exit(calloutCount > 0 && !crashed ? 0 : 1);
    }

    static void FlushEngineErrors()
    {
        try
        {
            var field = typeof(RealPlugin).GetField("log", BindingFlags.NonPublic | BindingFlags.Instance);
            var logs = field.GetValue(plug) as Dictionary<RealPlugin.DebugLevelEnum, Queue<InternalLog>>;
            foreach (var level in new[] { RealPlugin.DebugLevelEnum.Error, RealPlugin.DebugLevelEnum.Warning })
            {
                var messages = new List<InternalLog>();
                var queue = logs[level];
                lock (queue)
                    while (queue.Count > 0) messages.Add(queue.Dequeue());
                foreach (var message in messages) Err("[engine] " + message);
            }
        }
        catch (Exception ex) { Err("[host] could not read engine errors: " + ex.Message); }
    }

    static bool ReadIsInitialized(RealPlugin p)
    {
        var pi = typeof(RealPlugin).GetProperty("isInitialized", BindingFlags.NonPublic | BindingFlags.Instance);
        try { return pi != null && (bool)pi.GetValue(p, null); } catch { return false; }
    }
    static int ReadTriggerCount(RealPlugin p)
    {
        try { var fi = typeof(RealPlugin).GetField("Triggers", BindingFlags.NonPublic | BindingFlags.Instance);
              var l = fi != null ? fi.GetValue(p) as System.Collections.ICollection : null; return l != null ? l.Count : -1; }
        catch { return -1; }
    }

    static void BuildConfig(string file, List<string> packPaths)
    {
        var c = new Configuration
        {
            UseScarborough = false, WindowToMonitor = "",
            TtsMethod = Configuration.AudioRoutingMethodEnum.ACT, SoundMethod = Configuration.AudioRoutingMethodEnum.ACT,
            StartEndpointOnLaunch = false,
            UpdateNotifications = Configuration.UpdateNotificationsEnum.No, DefaultRepository = Configuration.UpdateNotificationsEnum.No,
            DebugLevel = RealPlugin.DebugLevelEnum.Info,
        };
        string relay = Environment.GetEnvironmentVariable("NYAA_TRIGGERNOMETRY_TELESTO_RELAY");
        string callback = Environment.GetEnvironmentVariable("NYAA_TRIGGERNOMETRY_CALLBACK_URI");
        Uri relayUri;
        if (Uri.TryCreate(relay, UriKind.Absolute, out relayUri))
        {
            c.Constants["TelestoEndpoint"].Value = relayUri.Host;
            c.Constants["TelestoPort"].Value = relayUri.Port.ToString(System.Globalization.CultureInfo.InvariantCulture);
        }
        if (!string.IsNullOrEmpty(callback)) c.Constants["TriggernometryEndpoint"].Value = callback;
        foreach (var packPath in packPaths)
        {
            try
            {
                var tex = TriggernometryExport.Unserialize(File.ReadAllText(packPath));
                if (tex == null || tex.Corrupted || tex.ExportedFolder == null) { Err("[host] WARN pack failed: " + packPath); continue; }
                if (c.Root.Folders == null) c.Root.Folders = new List<Folder>();
                c.Root.Folders.Add(tex.ExportedFolder);
                int n = PrepareActions(tex.ExportedFolder);
                if (relayUri != null) RouteTelestoRequests(tex.ExportedFolder, relay);
                Err("[host] grafted '" + tex.ExportedFolder.Name + "' (" + (tex.ExportedFolder.Triggers != null ? tex.ExportedFolder.Triggers.Count : 0) + " triggers)" + (n > 0 ? " [fixed " + n + " empty-asm script(s)]" : ""));
            }
            catch (Exception ex) { Err("[host] pack load error " + packPath + ": " + ex.Message); }
        }
        var xs = new XmlSerializer(typeof(Configuration));
        var settings = new System.Xml.XmlWriterSettings { Encoding = new System.Text.UTF8Encoding(false), Indent = true };
        using (var fs = new FileStream(file, FileMode.Create, FileAccess.Write))
        using (var xw = System.Xml.XmlWriter.Create(fs, settings)) xs.Serialize(xw, c);
    }

    static void RouteTelestoRequests(Folder folder, string relay)
    {
        if (folder.Triggers != null)
            foreach (var trigger in folder.Triggers)
                if (trigger.Actions != null)
                    RouteTelestoRequests(trigger.Actions, relay);
        if (folder.Folders != null)
            foreach (var child in folder.Folders) RouteTelestoRequests(child, relay);
    }

    static void RouteTelestoRequests(List<Triggernometry.Action> actions, string relay)
    {
        foreach (var action in actions)
        {
            if (action == null) continue;
            if (action.ActionType == "GenericJson")
            {
                Uri endpoint;
                string expression = action.JsonEndpointExpression ?? "";
                if (expression.Contains("TelestoEndpoint")
                    || (Uri.TryCreate(expression, UriKind.Absolute, out endpoint)
                        && endpoint.IsLoopback && endpoint.Port == 45678))
                    action.JsonEndpointExpression = relay;
            }
            if (action.LoopActions != null) RouteTelestoRequests(action.LoopActions, relay);
        }
    }

    static int PrepareActions(Folder f)
    {
        if (f == null) return 0;
        int n = 0;
        if (f.Triggers != null)
            foreach (var t in f.Triggers)
                if (t != null && t.Actions != null)
                {
                    n += PrepareActions(t.Actions);
                }
        if (f.Folders != null) foreach (var sub in f.Folders) n += PrepareActions(sub);
        return n;
    }

    static int PrepareActions(List<Triggernometry.Action> actions)
    {
        int n = 0;
        foreach (var action in actions)
        {
            if (action == null) continue;
            action.TTSRouting = Configuration.AudioRoutingMethodEnum.ACT;
            action.SoundRouting = Configuration.AudioRoutingMethodEnum.ACT;
            // The interpreter rejects an empty script reference list.
            if (action.ActionType == "ExecuteScript" && string.IsNullOrWhiteSpace(action.ExecScriptAssembliesExpression))
            { action.ExecScriptAssembliesExpression = "TriggernometryPlugin"; n++; }
            if (action.LoopActions != null) n += PrepareActions(action.LoopActions);
        }
        return n;
    }

    static readonly object _ol = new object();
    static void Out(string s) { lock (_ol) { Console.Out.WriteLine(s); Console.Out.Flush(); } }
    static void Err(string s) { lock (_ol) { Console.Error.WriteLine(s); Console.Error.Flush(); } }
    static void EmitStatus(bool active, string msg) { Out("{\"t\":\"status\",\"active\":" + (active ? "true" : "false") + ",\"msg\":" + J(msg) + "}"); }
    static string Truncate(string s, int n) { return s.Length <= n ? s : s.Substring(0, n); }
    static string J(string s) { return JsonSerializer.Serialize(s ?? "", jsonOptions); }
}
