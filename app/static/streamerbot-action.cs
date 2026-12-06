using System;
using System.Globalization;
using System.Net;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using Newtonsoft.Json;

public class CPHInline
{
    private const string Command = "!песня";
    private const int TimeoutMs = 5000;

    public bool Execute()
    {
        string description = Argument("musicgenDescription");
        string text = Argument("musicgenText", "message", "rawInput");
        bool commandTriggered = string.Equals(Argument("command"), Command, StringComparison.OrdinalIgnoreCase);
        if (description != null || commandTriggered)
        {
            text = Command + " " + (description ?? Argument("rawInput") ?? "");
        }
        if (text == null || !Regex.IsMatch(text, @"^!песня(?:\s|$)", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant))
        {
            return true;
        }
        if (text.Trim().Length == Command.Length)
        {
            CPH.LogWarn("MusicGen: используйте !песня <описание трека>.");
            return false;
        }

        string address = CPH.GetGlobalVar<string>("musicgenEndpoint", true);
        string key = CPH.GetGlobalVar<string>("musicgenKey", true);
        if (!Uri.TryCreate(address, UriKind.Absolute, out Uri endpoint) ||
            (endpoint.Scheme != Uri.UriSchemeHttps && !(endpoint.Scheme == Uri.UriSchemeHttp && endpoint.IsLoopback)) ||
            endpoint.AbsolutePath != "/api/integrations/streamerbot/events" ||
            !string.IsNullOrEmpty(endpoint.UserInfo) || !string.IsNullOrEmpty(endpoint.Query) ||
            !string.IsNullOrEmpty(endpoint.Fragment) || !Regex.IsMatch(key ?? "", @"\A[A-Za-z0-9_-]{43}\z"))
        {
            CPH.LogWarn("MusicGen: проверьте глобальные переменные musicgenEndpoint и musicgenKey.");
            return false;
        }

        string amount = Argument("musicgenAmount", "amount*", "amount", "daAmount");
        string currency = Argument("musicgenCurrency", "currency", "daCurrency");
        string kind = Argument("musicgenEventType");
        if (kind == null)
        {
            kind = commandTriggered ? "chat" : (amount != null ? "donation" : "custom");
        }
        byte[] data = Encoding.UTF8.GetBytes(JsonConvert.SerializeObject(new
        {
            event_id = Argument("musicgenEventId", "donationId", "messageId") ?? Guid.NewGuid().ToString("N"),
            event_type = kind,
            source = Argument("musicgenSource", "service", "platform") ?? "Streamer.bot",
            text,
            author = Argument("musicgenAuthor", "userName", "user", "donorName", "daName"),
            amount = Regex.IsMatch(amount ?? "", @"\A[0-9]{1,14}([.,][0-9]{1,6})?\z") ? amount : null,
            currency = Regex.IsMatch(currency ?? "", @"\A[A-Za-z]{3}\z") ? currency : null
        }));

        for (int attempt = 0; attempt < 2; attempt++)
        {
            try
            {
                int status = Send(endpoint, key, data);
                if (status >= 200 && status < 300)
                {
                    CPH.LogInfo("MusicGen: панель ответила HTTP " + status + ".");
                    return true;
                }
                if (attempt > 0 || (status != 408 && status < 500))
                {
                    CPH.LogWarn("MusicGen: панель отклонила отправку (HTTP " + status + ").");
                    return false;
                }
            }
            catch (WebException)
            {
                if (attempt > 0)
                {
                    CPH.LogWarn("MusicGen: панель недоступна.");
                    return false;
                }
            }
            Thread.Sleep(500);
        }
        return false;
    }

    private static int Send(Uri endpoint, string key, byte[] data)
    {
        var request = WebRequest.CreateHttp(endpoint);
        request.Method = "POST";
        request.AllowAutoRedirect = false;
        request.Timeout = TimeoutMs;
        request.ReadWriteTimeout = TimeoutMs;
        request.ContentType = "application/json; charset=utf-8";
        request.ContentLength = data.Length;
        request.Headers[HttpRequestHeader.Authorization] = "Bearer " + key;
        try
        {
            using (var stream = request.GetRequestStream())
            {
                stream.Write(data, 0, data.Length);
            }
            using (var response = (HttpWebResponse)request.GetResponse())
            {
                return (int)response.StatusCode;
            }
        }
        catch (WebException error) when (error.Response is HttpWebResponse response)
        {
            using (response)
            {
                return (int)response.StatusCode;
            }
        }
    }

    private string Argument(params string[] names)
    {
        foreach (string name in names)
        {
            if (CPH.TryGetArg(name, out object value))
            {
                string text = Convert.ToString(value, CultureInfo.InvariantCulture);
                if (!string.IsNullOrWhiteSpace(text))
                {
                    return text.Trim();
                }
            }
        }
        return null;
    }
}
