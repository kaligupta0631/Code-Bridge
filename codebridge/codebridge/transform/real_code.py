"""Rules for real Java EE projects (FR-T8): projects not made by the generator, with any package layout,
several Maven modules, and the full Java EE API (EJB, CDI, JPA, JMS, WebSocket, JSF, JNDI).

The generated projects go through `rule_based.transform_project` (servlets become controllers, DAOs
repositories). Real code is too varied for that, so this path keeps each class's design and moves it
onto Spring Boot 3 with the standard equivalent of every container service:

    T14 javax.* -> jakarta.* (Jakarta EE 10, the API level of Spring Boot 3)
    T15 EJB session beans -> @Service + @Transactional; @EJB -> @Autowired; transaction attributes,
        @Asynchronous, EJBException, SessionContext.setRollbackOnly()
    T16 CDI beans -> Spring components with the same scope; @Inject -> @Autowired; @Produces -> @Bean
    T17 servlets, filters and listeners kept on embedded Tomcat (@ServletComponentScan); JSPs kept
    T18 message-driven beans -> @Component + @JmsListener on an embedded Artemis broker
    T19 WebSocket endpoints registered by a ServerEndpointExporter
    T20 @Resource injection: data sources, JMS factories and destinations, managed executors
    T21 JNDI service-locator lookups -> SpringContext.lookup(name, Type.class)
    T22 EJB timers (@Schedule) -> @Scheduled
    T23 CDI events -> Spring application events
    T24 one Spring Boot 3 Maven project (starters for the APIs in use), application.properties

What has no Spring Boot runtime (JSF backing beans, CDI interceptors and decorators) is not compiled
against API stubs: such classes go to `manual/` with the reason. `compile_quarantine()` then compiles the
project and moves every class that still does not compile to `manual/` too, with its first compiler
error, until the rest compiles. The compile rate is the share of migrated classes left in the build.
"""
from __future__ import annotations

import difflib
import re
import shutil
import subprocess
from pathlib import Path

from .rule_based import SPRING_BOOT_VERSION, _clean, remove_spans

JAKARTA_PACKAGES = (r"servlet|persistence|validation|inject|json|websocket|ejb|transaction(?!\.xa)|jms|enterprise|"
                    r"faces|ws\.rs|interceptor|decorator|batch|mail|xml\.bind|security\.enterprise|"
                    r"annotation\.(?:PostConstruct|PreDestroy|Resource|Resources|Priority|ManagedBean|Generated|"
                    r"security|sql)")
JAKARTA = re.compile(r"\bjavax\.(" + JAKARTA_PACKAGES + r")\b")

EJB_BEANS = ("Stateless", "Stateful", "Singleton")
EJB_DROP = ("Local", "Remote", "LocalBean", "Startup", "TransactionManagement", "ConcurrencyManagement", "Lock",
            "AccessTimeout", "DependsOn", "Remove")
CDI_SCOPES = {"ApplicationScoped": None, "Dependent": None, "RequestScoped": "RequestScope",
              "SessionScoped": "SessionScope", "ConversationScoped": "SessionScope"}
RESOURCE_AUTOWIRED = {"DataSource", "ConnectionFactory", "QueueConnectionFactory", "TopicConnectionFactory",
                      "ManagedExecutorService", "ManagedScheduledExecutorService", "ManagedThreadFactory",
                      "ExecutorService", "ThreadFactory", "ScheduledExecutorService"}
CONCURRENCY = {"ManagedExecutorService": "java.util.concurrent.ExecutorService",
               "ManagedScheduledExecutorService": "java.util.concurrent.ScheduledExecutorService",
               "ManagedThreadFactory": "java.util.concurrent.ThreadFactory"}
EJB_CHECKED = {"FinderException": "Exception", "CreateException": "Exception", "RemoveException": "Exception",
               "ObjectNotFoundException": "FinderException", "DuplicateKeyException": "CreateException"}
EE_API_GROUPS = ("javax.", "jakarta.", "org.hibernate.javax.persistence", "taglibs", "org.jboss.spec",
                 "org.apache.geronimo.specs", "com.ibm.websphere.appserver.api")

# type renames that keep behaviour (the test agent compares business rules modulo these)
RENAMED_TYPES = {"EJBException": "RuntimeException"}

KIND_TARGET = {
    "servlet": "servlet kept on embedded Tomcat (@ServletComponentScan), jakarta.servlet",
    "filter": "filter kept on embedded Tomcat (@ServletComponentScan)",
    "listener": "listener kept on embedded Tomcat (@ServletComponentScan)",
    "ejb": "@Service + @Transactional (EJB container services mapped to Spring)",
    "mdb": "@Component + @JmsListener (embedded Artemis broker)",
    "cdi": "Spring @Component with the same scope",
    "producer": "@Configuration with @Bean methods",
    "entity": "JPA entity, jakarta.persistence",
    "websocket": "@ServerEndpoint registered by ServerEndpointExporter",
    "jaxrs": "JAX-RS resource on Jersey (spring-boot-starter-jersey)",
    "jsf": "manual: JSF backing bean (Spring Boot has no JSF runtime; port the view or add JoinFaces)",
    "interceptor": "manual: CDI interceptor or decorator (rewrite as a Spring AOP aspect)",
    "helper": "plain class, jakarta namespace",
}
KIND_LAYER = {"entity": "model", "helper": "util", "interceptor": "util", "ejb": "service", "mdb": "service",
              "cdi": "service", "producer": "service", "servlet": "web", "filter": "web", "listener": "web",
              "websocket": "web", "jaxrs": "web", "jsf": "web"}
MANUAL_KINDS = {"jsf", "interceptor"}


# ----------------------------------------------------------------------------
# classification (planner targets) and small text helpers
# ----------------------------------------------------------------------------
def classify(c, text: str) -> str:
    a = set(c.annotations)
    if "faces" in text and re.search(r"^import\s+javax\.faces\.", text, re.M):
        return "jsf"
    if a & {"Interceptor", "Decorator"} or re.search(r"@interface\s+\w+[^{]*{", text) and "InterceptorBinding" in text:
        return "interceptor"
    if "MessageDriven" in a:
        return "mdb"
    if a & set(EJB_BEANS):
        return "ejb"
    if "WebServlet" in a or c.superclass in ("HttpServlet", "GenericServlet"):
        return "servlet"
    if "WebFilter" in a:
        return "filter"
    if "WebListener" in a:
        return "listener"
    if "ServerEndpoint" in a:
        return "websocket"
    if "Path" in a or "ApplicationPath" in a:
        return "jaxrs"
    if a & {"Entity", "Embeddable", "MappedSuperclass"}:
        return "entity"
    if re.search(r"@Produces\b", text) and "ws.rs" not in text:
        return "producer"
    if a & (set(CDI_SCOPES) | {"Named"}):
        return "cdi"
    return "helper"


def common_package(packages) -> str:
    parts = [p.split(".") for p in packages if p]
    if not parts:
        return "app"
    out = []
    for seg in zip(*parts):
        if len(set(seg)) != 1:
            break
        out.append(seg[0])
    return ".".join(out) or parts[0][0]


def _span(text: str, start: int) -> int:
    """End index (exclusive) of the parenthesised group starting at text[start] == '('."""
    depth, i, quote = 0, start, None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 1
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return len(text)


def annotations(text: str, name: str):
    """(start, end, args) of every @name / @name(...) annotation; args is the text inside the parentheses."""
    out = []
    for m in re.finditer(r"@" + re.escape(name) + r"\b(?!\.)", text):
        end, args = m.end(), None
        k = end
        while k < len(text) and text[k] in " \t":
            k += 1
        if k < len(text) and text[k] == "(":
            end = _span(text, k)
            args = text[k + 1:end - 1]
        out.append((m.start(), end, args))
    return out


def replace_annotation(text: str, name: str, repl) -> str:
    """Replace each @name(...) by repl(args) (a string; "" removes it, with its line if it stood alone)."""
    for start, end, args in reversed(annotations(text, name)):
        new = repl(args) if callable(repl) else repl
        if not new:
            ls = text.rfind("\n", 0, start) + 1
            le = text.find("\n", end)
            le = len(text) if le < 0 else le
            if not text[ls:start].strip() and not text[end:le].strip():
                start, end = ls, le + 1
            else:
                while end < len(text) and text[end] in " \t":
                    end += 1
        text = text[:start] + new + text[end:]
    return text


def add_imports(text: str, imports) -> str:
    need = [i for i in sorted(set(imports)) if not re.search(r"^import\s+" + re.escape(i) + r";", text, re.M)]
    if not need:
        return text
    block = "".join(f"import {i};\n" for i in need)
    m = list(re.finditer(r"^import\s+[\w.*]+;\s*$", text, re.M))
    if m:
        pos = m[-1].end() + 1
        return text[:pos] + block + text[pos:]
    m = re.search(r"^package\s+[\w.]+;\s*$", text, re.M)
    pos = m.end() + 1 if m else 0
    return text[:pos] + "\n" + block + text[pos:]


def drop_imports(text: str, pattern: str) -> str:
    return re.sub(r"^import\s+(?:static\s+)?" + pattern + r"[\w.*]*;[ \t]*\r?\n", "", text, flags=re.M)


def annotate_type(text: str, line: str) -> str:
    """Put an annotation line right above the first top-level type declaration."""
    m = re.search(r"^(?:(?:public|abstract|final|strictfp)\s+)*(?:class|interface|enum|@interface|record)\s+\w+",
                  text, re.M)
    if not m:
        return text
    return text[:m.start()] + line + "\n" + text[m.start():]


def _arg(args: str | None, key: str) -> str | None:
    if not args:
        return None
    m = re.search(rf"\b{key}\s*=\s*\"([^\"]*)\"", args)
    return m.group(1) if m else None


# ----------------------------------------------------------------------------
# rules
# ----------------------------------------------------------------------------
def to_jakarta(text: str, cls: str, log: list) -> str:
    new = JAKARTA.sub(lambda m: "jakarta." + m.group(1), text)
    if new != text:
        log.append(f"{cls}: T14 javax -> jakarta")
    return new


def ejb_to_spring(text: str, cls: str, log: list, base_pkg: str = "", checked: set | None = None) -> str:
    imports, did = set(), []
    is_bean = any(annotations(text, a) for a in EJB_BEANS)
    bean_managed = "TransactionManagementType.BEAN" in text
    if is_bean:
        for a in EJB_BEANS:
            text = replace_annotation(text, a, "")
        text = annotate_type(text, "@Service")
        imports.add("org.springframework.stereotype.Service")
        if not bean_managed and not annotations(text, "TransactionAttribute"):
            text = annotate_type(text, "@Transactional")   # EJB default: REQUIRED on every business method
            imports.add("org.springframework.transaction.annotation.Transactional")
        did.append("@Service" + ("" if bean_managed else " + @Transactional"))
    for a in EJB_DROP:
        if annotations(text, a):
            text = replace_annotation(text, a, "")
            did.append(f"@{a} removed")
    if annotations(text, "EJB"):
        text = replace_annotation(text, "EJB", "@Autowired")
        imports.add("org.springframework.beans.factory.annotation.Autowired")
        did.append("@EJB -> @Autowired")
    if annotations(text, "TransactionAttribute"):
        def tx(args):
            m = re.search(r"TransactionAttributeType\.(\w+)", args or "")
            return f"@Transactional(propagation = Propagation.{m.group(1) if m else 'REQUIRED'})"
        text = replace_annotation(text, "TransactionAttribute", tx)
        imports |= {"org.springframework.transaction.annotation.Transactional",
                    "org.springframework.transaction.annotation.Propagation"}
        did.append("@TransactionAttribute -> @Transactional")
    if annotations(text, "Asynchronous"):
        text = replace_annotation(text, "Asynchronous", "@Async")
        imports.add("org.springframework.scheduling.annotation.Async")
        did.append("@Asynchronous -> @Async")
    if re.search(r"\bEJBException\b", text):   # same rename as RENAMED_TYPES (rule comparison)
        text = drop_imports(text, r"jakarta\.ejb\.EJBException\b")
        text = re.sub(r"\b(?:jakarta\.ejb\.)?EJBException\b", "RuntimeException", text)
        text = text.replace(".getCausedByException()", ".getCause()")
        did.append("EJBException -> RuntimeException")
    used = [e for e in EJB_CHECKED if re.search(rf"\b{e}\b", text)]
    if used and base_pkg:   # EJB 2 checked exceptions: same-named project classes keep the checked semantics
        for e in used:
            text = drop_imports(text, rf"jakarta\.ejb\.{e}\b")
            text = re.sub(rf"\bjakarta\.ejb\.{e}\b", e, text)
            if checked is not None:
                checked.add(e)
        own = re.search(r"^package\s+([\w.]+);", text, re.M)
        if not own or own.group(1) != base_pkg:
            imports |= {f"{base_pkg}.{e}" for e in used}
        did.append(", ".join(used) + f" -> {base_pkg}")
    # SessionContext / MessageDrivenContext: only setRollbackOnly() has a Spring equivalent
    for m in re.finditer(r"(@Resource\b[^;]*?)?\b(?:private|protected|public)?\s*(?:SessionContext|EJBContext|"
                         r"MessageDrivenContext)\s+(\w+)\s*;[ \t]*\r?\n?", text):
        var = m.group(2)
        text = text.replace(m.group(0), "")
        text = re.sub(rf"\b{var}\.setRollbackOnly\(\)",
                      "TransactionAspectSupport.currentTransactionStatus().setRollbackOnly()", text)
        text = re.sub(rf"\b{var}\.getBusinessObject\(", 'SpringContext.lookup("", ', text)   # own proxy
        imports.add("org.springframework.transaction.interceptor.TransactionAspectSupport")
        did.append(f"{var}.setRollbackOnly() -> TransactionAspectSupport")
    if did:
        text = drop_imports(text, r"jakarta\.ejb\.")
        text = add_imports(text, imports)
        log.append(f"{cls}: T15 " + ", ".join(did))
    return text


def cdi_to_spring(text: str, cls: str, log: list, kind: str) -> str:
    imports, did = set(), []
    if annotations(text, "Inject"):
        text = replace_annotation(text, "Inject", "@Autowired")
        imports.add("org.springframework.beans.factory.annotation.Autowired")
        did.append("@Inject -> @Autowired")
    scope = None
    producer = kind == "producer" or bool(annotations(text, "Produces"))
    for a, spring in CDI_SCOPES.items():
        if annotations(text, a):
            scope = scope or spring or ""
            text = replace_annotation(text, a, "")
    if producer:   # a producer's own scope does not apply to what it produces: plain @Configuration
        scope = None
    named = annotations(text, "Named")
    class_named = [n for n in named if re.match(r"\s*(?:@\w+(?:\([^)]*\))?\s*)*(public\s+|final\s+|abstract\s+)*class\b",
                                                 text[n[1]:])]
    if scope is not None or class_named:
        name = re.search(r"\"([^\"]+)\"", class_named[0][2] or "") if class_named and class_named[0][2] else None
        if class_named:
            s, e, _ = class_named[0]
            text = text[:s] + text[e:].lstrip(" \t\r\n") if not text[s - 1:s].strip() else text[:s] + text[e:]
        if kind not in ("ejb", "mdb") and not producer and "@Service" not in text and "@Component" not in text:
            text = annotate_type(text, f'@Component("{name.group(1)}")' if name else "@Component")
            imports.add("org.springframework.stereotype.Component")
        if scope:
            text = annotate_type(text, f"@{scope}")
            imports.add(f"org.springframework.web.context.annotation.{scope}")
        did.append("CDI bean -> @Component" + (f" @{scope}" if scope else ""))
    if producer:
        text = replace_annotation(text, "Produces", "@Bean")
        if "@Configuration" not in text:
            text = replace_annotation(text, "Component", "")
            text = annotate_type(text, "@Configuration")
        imports |= {"org.springframework.context.annotation.Bean",
                    "org.springframework.context.annotation.Configuration"}
        did.append("@Produces -> @Bean")
    # T23 CDI events -> Spring application events
    if re.search(r"\bEvent<[\w<>, ]+>\s+\w+", text):
        text = re.sub(r"\bEvent<[\w<>, ]+>(\s+)(\w+)", r"ApplicationEventPublisher\1\2", text)
        for var in re.findall(r"ApplicationEventPublisher\s+(\w+)", text):
            text = re.sub(rf"\b{var}\.fire\(", f"{var}.publishEvent(", text)
        imports.add("org.springframework.context.ApplicationEventPublisher")
        did.append("T23 Event<T>.fire -> ApplicationEventPublisher.publishEvent")
    if "@Observes" in text:
        for m in reversed(list(re.finditer(r"@Observes\b", text))):
            ls = text.rfind("\n", 0, text.rfind("(", 0, m.start())) + 1   # line of the method's "("
            indent = re.match(r"[ \t]*", text[ls:]).group(0)
            text = text[:ls] + f"{indent}@EventListener\n" + text[ls:]
        text = re.sub(r"@Observes\s+(?:@\w+\s+)*", "", text)
        imports.add("org.springframework.context.event.EventListener")
        did.append("T23 @Observes -> @EventListener")
    if did:
        text = drop_imports(text, r"jakarta\.enterprise\.")
        text = drop_imports(text, r"jakarta\.inject\.Inject")
        text = add_imports(text, imports)
        log.append(f"{cls}: T16 " + ", ".join(did))
    return text


def mdb_to_listener(text: str, cls: str, log: list, topics: set) -> str:
    found = annotations(text, "MessageDriven")
    if not found:
        return text
    args = found[0][2] or ""
    props = dict(re.findall(r'propertyName\s*=\s*"(\w+)"\s*,\s*propertyValue\s*=\s*"([^"]*)"', args))
    dest = props.get("destinationLookup") or props.get("destination") or _arg(args, "mappedName") or cls
    name = dest.rsplit("/", 1)[-1]
    is_topic = "Topic" in props.get("destinationType", "") or "topic" in name.lower()
    text = replace_annotation(text, "MessageDriven", "")
    text = annotate_type(text, "@Component")
    factory = ', containerFactory = "topicListenerFactory"' if is_topic else ""
    text = re.sub(r"(\n([ \t]*)public\s+void\s+onMessage\s*\()",
                  lambda m: f'\n{m.group(2)}@JmsListener(destination = "{name}"{factory})' + m.group(1), text, count=1)
    if is_topic:
        topics.add(name)
    text = add_imports(text, {"org.springframework.stereotype.Component", "org.springframework.jms.annotation.JmsListener"})
    text = drop_imports(text, r"jakarta\.ejb\.")
    log.append(f"{cls}: T18 message-driven bean -> @Component + @JmsListener(\"{name}\")")
    return text


def resources_to_injection(text: str, cls: str, log: list, destinations: dict) -> str:
    """T20: @Resource fields -> @Autowired (data sources, JMS factories, executors) or a named JMS destination."""
    imports, did = set(), []
    for t, java in CONCURRENCY.items():
        if re.search(rf"\b{t}\b", text):
            text = re.sub(rf"\b{t}\b", java.rsplit(".", 1)[1], text)
            imports.add(java)
            did.append(f"{t} -> {java.rsplit('.', 1)[1]}")
    text = drop_imports(text, r"jakarta\.enterprise\.concurrent\.")

    def field_type(end):
        m = re.match(r"\s*(?:@\w+\s*)*(?:(?:private|protected|public|static|final)\s+)*([\w.]+)\s+\w+\s*[;=]",
                     text[end:])
        return m.group(1).rsplit(".", 1)[-1] if m else None

    out = []
    for start, end, args in reversed(annotations(text, "Resource")):
        t = field_type(end)
        if t in ("Queue", "Topic"):
            name = (_arg(args, "lookup") or _arg(args, "name") or _arg(args, "mappedName") or "").rsplit("/", 1)[-1]
            if name:
                destinations[name] = t
                text = text[:start] + f'@Autowired @Qualifier("{name}")' + text[end:]
                imports |= {"org.springframework.beans.factory.annotation.Autowired",
                            "org.springframework.beans.factory.annotation.Qualifier"}
                out.append(f"{t} {name}")
        elif t in RESOURCE_AUTOWIRED:
            text = text[:start] + "@Autowired" + text[end:]
            imports.add("org.springframework.beans.factory.annotation.Autowired")
            out.append(t)
    if out:
        did.append("@Resource -> injection: " + ", ".join(sorted(set(out))))
    if did:
        text = add_imports(text, imports)
        log.append(f"{cls}: T20 " + "; ".join(did))
    return text


LOOKUP = re.compile(r"\(\s*([\w.]+)\s*\)\s*(?:[\w.]+|new\s+InitialContext\(\s*\))\s*\.lookup\(\s*([^()]*?)\s*\)")


def lookups_to_spring(text: str, cls: str, log: list, base_pkg: str) -> str:
    n = len(LOOKUP.findall(text))
    text = LOOKUP.sub(lambda m: f"SpringContext.lookup({m.group(2)}, {m.group(1)}.class)", text)
    if "SpringContext.lookup(" not in text:
        return text
    pkg = re.search(r"^package\s+([\w.]+);", text, re.M)
    if not pkg or pkg.group(1) != base_pkg:
        text = add_imports(text, {f"{base_pkg}.SpringContext"})
    if n:
        log.append(f"{cls}: T21 {n} JNDI lookup(s) -> SpringContext.lookup")
    return text


def schedules_to_spring(text: str, cls: str, log: list) -> str:
    found = annotations(text, "Schedule")
    if not found:
        return text

    def cron(args):
        f = lambda k, d: _arg(args, k) or d
        return (f'@Scheduled(cron = "{f("second", "0")} {f("minute", "0")} {f("hour", "0")} '
                f'{f("dayOfMonth", "*")} {f("month", "*")} {f("dayOfWeek", "*")}")')
    text = replace_annotation(text, "Schedule", cron)
    # Spring calls a timer through the bean's proxy, which cannot reach a private method (EJB could)
    text, n = re.subn(r"(@Scheduled\([^)]*\)\s*)private\s+", r"\1", text)
    text = add_imports(text, {"org.springframework.scheduling.annotation.Scheduled"})
    log.append(f"{cls}: T22 @Schedule -> @Scheduled (cron)" + (", private timer made package-private" if n else ""))
    return text


# ----------------------------------------------------------------------------
# the project
# ----------------------------------------------------------------------------
def _uses(texts, pattern) -> bool:
    return any(re.search(pattern, t) for t in texts)


def spring_pom_real(name: str, group: str, texts: list[str], legacy_deps: list[dict], war: bool) -> str:
    deps = [("org.springframework.boot", "spring-boot-starter-web", None, None)]
    if _uses(texts, r"jakarta\.persistence\."):
        deps.append(("org.springframework.boot", "spring-boot-starter-data-jpa", None, None))
    if _uses(texts, r"jakarta\.validation\."):
        deps.append(("org.springframework.boot", "spring-boot-starter-validation", None, None))
    if _uses(texts, r"jakarta\.websocket\."):
        deps.append(("org.springframework.boot", "spring-boot-starter-websocket", None, None))
    if _uses(texts, r"jakarta\.jms\.|@JmsListener"):
        deps += [("org.springframework.boot", "spring-boot-starter-artemis", None, None),
                 ("org.apache.activemq", "artemis-jakarta-server", None, None)]
    if _uses(texts, r"jakarta\.ws\.rs\."):
        deps.append(("org.springframework.boot", "spring-boot-starter-jersey", None, None))
    if _uses(texts, r"jakarta\.json\."):
        deps += [("jakarta.json", "jakarta.json-api", "2.1.3", None), ("org.eclipse.parsson", "parsson", "1.1.7", None)]
    if _uses(texts, r"jakarta\.inject\."):
        deps.append(("jakarta.inject", "jakarta.inject-api", "2.0.1", None))
    if war:
        deps += [("org.apache.tomcat.embed", "tomcat-embed-jasper", None, None),
                 ("jakarta.servlet.jsp.jstl", "jakarta.servlet.jsp.jstl-api", None, None),
                 ("org.glassfish.web", "jakarta.servlet.jsp.jstl", None, None)]
    seen = {(g, a) for g, a, _, _ in deps}
    for d in legacy_deps:   # third-party libraries carry over; Java EE APIs are replaced by the starters
        if d["groupId"].startswith(EE_API_GROUPS) or d["artifactId"] in ("javaee-api", "javaee-web-api") \
                or not d["groupId"] or d["scope"] in ("provided", "test", "import") or (d["groupId"], d["artifactId"]) in seen:
            continue
        deps.append((d["groupId"], d["artifactId"], d["version"] or None, None))
        seen.add((d["groupId"], d["artifactId"]))
    deps += [("com.h2database", "h2", None, "runtime"), ("org.springframework.boot", "spring-boot-starter-test", None, "test")]
    body = "".join(
        f"""        <dependency>
            <groupId>{g}</groupId>
            <artifactId>{a}</artifactId>
""" + (f"            <version>{v}</version>\n" if v else "") + (f"            <scope>{s}</scope>\n" if s else "")
        + "        </dependency>\n" for g, a, v, s in deps)
    props = ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
         xsi:schemaLocation="http://maven.apache.org/POM/4.0.0 https://maven.apache.org/xsd/maven-4.0.0.xsd">
    <modelVersion>4.0.0</modelVersion>
    <parent>
        <groupId>org.springframework.boot</groupId>
        <artifactId>spring-boot-starter-parent</artifactId>
        <version>{SPRING_BOOT_VERSION}</version>
        <relativePath/>
    </parent>
    <groupId>{group}</groupId>
    <artifactId>{name}</artifactId>
    <version>1.0.0</version>
    <packaging>{"war" if war else "jar"}</packaging>
    <properties>
        <java.version>17</java.version>
{props}    </properties>
    <dependencies>
{body}    </dependencies>
    <build>
        <plugins>
            <plugin>
                <groupId>org.springframework.boot</groupId>
                <artifactId>spring-boot-maven-plugin</artifactId>
            </plugin>
        </plugins>
    </build>
</project>
"""


def _java(pkg: str, body: str) -> str:
    return f"package {pkg};\n\n{body}"


def support_classes(pkg: str, texts: list[str], destinations: dict, topics: set, endpoints: list[str],
                    jaxrs: list[str]) -> dict[str, str]:
    """Generated classes: the application, the JNDI bridge, and the configuration the rules rely on."""
    enable = ["@ServletComponentScan"]
    imports = ["org.springframework.boot.SpringApplication", "org.springframework.boot.autoconfigure.SpringBootApplication",
               "org.springframework.boot.web.servlet.ServletComponentScan"]
    if _uses(texts, r"@JmsListener"):
        enable.append("@EnableJms")
        imports.append("org.springframework.jms.annotation.EnableJms")
    if _uses(texts, r"@Scheduled\b"):
        enable.append("@EnableScheduling")
        imports.append("org.springframework.scheduling.annotation.EnableScheduling")
    if _uses(texts, r"@Async\b"):
        enable.append("@EnableAsync")
        imports.append("org.springframework.scheduling.annotation.EnableAsync")
    out = {"Application": _java(pkg, "".join(f"import {i};\n" for i in sorted(imports)) + f"""
@SpringBootApplication
{chr(10).join(enable)}
public class Application {{

    public static void main(String[] args) {{
        SpringApplication.run(Application.class, args);
    }}
}}
""")}
    if _uses(texts, r"SpringContext\.lookup"):
        out["SpringContext"] = _java(pkg, """import org.springframework.beans.factory.config.BeanFactoryPostProcessor;
import org.springframework.beans.factory.config.ConfigurableListableBeanFactory;
import org.springframework.context.ApplicationContext;
import org.springframework.context.ApplicationContextAware;
import org.springframework.stereotype.Component;

/**
 * Replaces JNDI lookups (T21): a bean named after the last part of the JNDI name, else the bean of that type.
 * A (no-op) bean factory post-processor, so Spring creates it before the web server starts: servlets,
 * listeners and static initialisers that looked things up in JNDI at startup find the context set.
 */
@Component
public class SpringContext implements ApplicationContextAware, BeanFactoryPostProcessor {

    private static ApplicationContext context;

    @Override
    public void setApplicationContext(ApplicationContext applicationContext) {
        context = applicationContext;
    }

    @Override
    public void postProcessBeanFactory(ConfigurableListableBeanFactory beanFactory) {
    }

    public static <T> T lookup(String jndiName, Class<T> type) {
        String name = jndiName.substring(jndiName.lastIndexOf('/') + 1);
        if (context.containsBean(name) && type.isInstance(context.getBean(name))) {
            return context.getBean(name, type);
        }
        return context.getBean(type);
    }
}
""")
    concurrency = [t for t in ("ExecutorService", "ThreadFactory", "ScheduledExecutorService")
                   if _uses(texts, rf"import java\.util\.concurrent\.{t};")]
    if concurrency:
        beans = {"ExecutorService": "Executors.newCachedThreadPool()", "ThreadFactory": "Executors.defaultThreadFactory()",
                 "ScheduledExecutorService": "Executors.newScheduledThreadPool(2)"}
        out["ConcurrencyConfig"] = _java(pkg, "import java.util.concurrent.*;\n\n"
                                         "import org.springframework.context.annotation.Bean;\n"
                                         "import org.springframework.context.annotation.Configuration;\n"
                                         "import org.springframework.context.annotation.Primary;\n\n"
                                         "/** Managed executors and thread factories of the application server (T20); primary over Spring's own. */\n"
                                         "@Configuration\npublic class ConcurrencyConfig {\n" + "".join(
            f"\n    @Bean\n    @Primary\n    public {t} {t[0].lower() + t[1:]}() {{\n        return {beans[t]};\n    }}\n"
            for t in concurrency) + "}\n")
    jms_names = dict(destinations)
    jms_names.update({t: "Topic" for t in topics})
    if jms_names or _uses(texts, r"@JmsListener"):
        method = lambda n: re.sub(r"\W", "", n[0].lower() + n[1:])
        beans = "".join(f"""
    @Bean("{n}")
    public {t} {method(n)}() {{
        return new ActiveMQ{t}("{n}");
    }}
""" for n, t in sorted(jms_names.items()))
        out["JmsConfig"] = _java(pkg, """import jakarta.jms.ConnectionFactory;
import jakarta.jms.Queue;
import jakarta.jms.Topic;

import org.apache.activemq.artemis.jms.client.ActiveMQQueue;
import org.apache.activemq.artemis.jms.client.ActiveMQTopic;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.jms.config.DefaultJmsListenerContainerFactory;

/** JMS destinations of the application server, on the embedded Artemis broker (T18, T20). */
@Configuration
public class JmsConfig {

    @Bean
    public DefaultJmsListenerContainerFactory topicListenerFactory(ConnectionFactory connectionFactory) {
        DefaultJmsListenerContainerFactory factory = new DefaultJmsListenerContainerFactory();
        factory.setConnectionFactory(connectionFactory);
        factory.setPubSubDomain(true);
        return factory;
    }
""" + beans + "}\n")
    if endpoints:
        out["WebSocketConfig"] = _java(pkg, """import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.web.socket.server.standard.ServerEndpointExporter;

/** Registers the @ServerEndpoint classes with embedded Tomcat (T19); the container creates one per session. */
@Configuration
public class WebSocketConfig {

    @Bean
    public ServerEndpointExporter serverEndpointExporter() {
        ServerEndpointExporter exporter = new ServerEndpointExporter();
        exporter.setAnnotatedEndpointClasses(""" + ", ".join(f"{e}.class" for e in endpoints) + """);
        return exporter;
    }
}
""")
    if jaxrs:
        out["JerseyConfig"] = _java(pkg, """import org.glassfish.jersey.server.ResourceConfig;
import org.springframework.context.annotation.Configuration;

/** JAX-RS resources on Jersey (spring-boot-starter-jersey). */
@Configuration
public class JerseyConfig extends ResourceConfig {

    public JerseyConfig() {
""" + "".join(f"        register({r}.class);\n" for r in jaxrs) + """    }
}
""")
    return out


def transform_real_project(legacy_dir, out_dir, analysis: dict, meta: dict, approved_dead: bool = True,
                           pm=None) -> dict:
    """Migrate a real Java EE project (any layout, several modules) to one Spring Boot 3 project."""
    from ..analysis.javaparse import ingest
    legacy_dir, out_dir = Path(legacy_dir), Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    pm = pm or ingest(legacy_dir)
    pkg = meta["package"]
    log, diffs, file_map, manual = [], [], {}, []
    destinations, topics, endpoints, jaxrs = {}, set(), [], []

    dead = analysis["dead_code"] if approved_dead else {"dead_classes": [], "dead_methods": [], "dead_branches": []}
    by_file: dict[str, list] = {}
    for c in pm.classes.values():
        by_file.setdefault(c.file, []).append(c)
    dead_cls = {d["class"] for d in dead["dead_classes"]}
    spans: dict[str, list] = {}
    for d in dead["dead_classes"]:
        c = pm.classes.get(d["class"])
        if c and any(o.name != c.name and o.start < c.start for o in by_file.get(c.file, [])):   # nested
            spans.setdefault(c.file, []).append((c.start, c.end))
    for d in dead["dead_methods"]:
        c = pm.classes.get(d["class"])
        body = c and next((m for m in c.methods if m.start == d["start_line"]), None)
        if d["class"] in dead_cls or body is None:
            continue
        if not body.node or body.node.child_by_field_name("body") is None:
            log.append(f"{d['class']}: T1 kept abstract/interface method {d['method']} (implementations override it)")
            continue
        spans.setdefault(d["file"], []).append((d["start_line"], d["end_line"]))
    for d in dead["dead_branches"]:
        spans.setdefault(d["file"], []).append((d["start_line"], d["end_line"]))

    # interceptor bindings whose interceptor cannot move: their uses are removed with the interceptor
    bindings = {Path(rel).stem for rel, t in pm.sources.items()
                if re.search(r"@interface\s+\w+", t) and "InterceptorBinding" in t}
    texts, checked = {}, set()
    for rel in sorted(pm.sources):
        classes = by_file.get(rel, [])
        top = min(classes, key=lambda c: c.start) if classes else None
        cls = top.name if top else Path(rel).stem
        sub = rel.split("src/main/java/", 1)[-1]
        new_rel = f"src/main/java/{sub}"
        src = (legacy_dir / rel).read_text(encoding="utf-8", errors="replace")
        if cls in dead_cls:
            log.append(f"{cls}: T1 removed (no path from any entry point)")
            continue
        text = src
        if rel in spans:
            text = remove_spans(text, sorted(set(spans[rel])))
            log.append(f"{cls}: T1 removed {len(set(spans[rel]))} dead member(s)")
        kind = classify(top, src) if top else ("interceptor" if cls in bindings else "helper")
        rule_log: list[str] = []
        text = to_jakarta(text, cls, rule_log)
        if kind in MANUAL_KINDS:
            manual.append({"class": cls, "file": new_rel, "reason": KIND_TARGET[kind].split(": ", 1)[1],
                           "stage": "rules"})
            rule_log.append(f"{cls}: not migrated ({KIND_TARGET[kind]})")
            new_rel = "manual/" + new_rel
        else:
            gone = [b for b in bindings if annotations(text, b)]
            for b in gone:
                text = replace_annotation(text, b, "")
                text = drop_imports(text, re.escape(f"{pkg}.") + r"[\w.]*\b" + b + r"\b")
            if gone:
                rule_log.append(f"{cls}: interceptor binding {', '.join(gone)} removed (the interceptor is manual)")
            text = ejb_to_spring(text, cls, rule_log, pkg, checked)
            text = mdb_to_listener(text, cls, rule_log, topics)
            text = cdi_to_spring(text, cls, rule_log, kind)
            text = resources_to_injection(text, cls, rule_log, destinations)
            text = lookups_to_spring(text, cls, rule_log, pkg)
            text = schedules_to_spring(text, cls, rule_log)
            if kind in ("servlet", "filter", "listener"):
                rule_log.append(f"{cls}: T17 kept as {kind} on embedded Tomcat (@ServletComponentScan)")
            if kind == "websocket":
                endpoints.append(f"{top.package}.{cls}")
                rule_log.append(f"{cls}: T19 endpoint registered by ServerEndpointExporter")
            if kind == "jaxrs" and "Path" in top.annotations:
                jaxrs.append(f"{top.package}.{cls}")
        text = _clean(text)
        log += rule_log
        p = out_dir / new_rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        file_map[rel] = new_rel
        texts[new_rel] = text
        if text != src:
            diffs.append({"legacy": rel, "modern": new_rel, "diff": "".join(difflib.unified_diff(
                src.splitlines(True), text.splitlines(True), fromfile=f"legacy/{rel}", tofile=f"modern/{new_rel}"))})

    # views, static files and resources of every module (JSPs keep working on embedded Tomcat + Jasper)
    war = False
    for mod in pm.modules:
        webapp = legacy_dir / mod / "src/main/webapp"
        for f in (sorted(webapp.rglob("*")) if webapp.is_dir() else []):
            if not f.is_file() or f.suffix in (".class", ".jar") or "WEB-INF/classes" in f.as_posix():
                continue
            dst = out_dir / "src/main/webapp" / f.relative_to(webapp)
            dst.parent.mkdir(parents=True, exist_ok=True)
            if f.suffix in (".jsp", ".jspf", ".tag", ".tld", ".xml"):
                dst.write_text(JAKARTA.sub(lambda m: "jakarta." + m.group(1),
                                           f.read_text(encoding="utf-8", errors="replace")), encoding="utf-8")
                war = war or f.suffix in (".jsp", ".jspf")
            else:
                shutil.copy(f, dst)
        res = legacy_dir / mod / "src/main/resources"
        for f in (sorted(res.rglob("*")) if res.is_dir() else []):
            if f.is_file() and f.name not in ("persistence.xml", "beans.xml", "ejb-jar.xml"):
                dst = out_dir / "src/main/resources" / f.relative_to(res)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(f, dst)
    log.append(f"views: T17 {'JSPs and static files' if war else 'static files'} kept under src/main/webapp")

    pkg_dir = out_dir / "src/main/java" / pkg.replace(".", "/")
    pkg_dir.mkdir(parents=True, exist_ok=True)
    compiled_texts = [t for r, t in texts.items() if not r.startswith("manual/")]
    for e in list(checked):
        if EJB_CHECKED[e] != "Exception":
            checked.add(EJB_CHECKED[e])
    for e in sorted(checked):   # T15: EJB 2 checked exceptions, same names and hierarchy
        (pkg_dir / f"{e}.java").write_text(_java(pkg, f"/** Replaces jakarta.ejb.{e} (T15), still a checked exception. */\n"
                                                      f"public class {e} extends {EJB_CHECKED[e]} {{\n\n"
                                                      f"    public {e}() {{\n    }}\n\n"
                                                      f"    public {e}(String message) {{\n        super(message);\n    }}\n}}\n"),
                                           encoding="utf-8")
        log.append(f"{e}: T15 generated (checked exception)")
    for name, body in support_classes(pkg, compiled_texts, destinations, topics, endpoints, jaxrs).items():
        (pkg_dir / f"{name}.java").write_text(body, encoding="utf-8")
        log.append(f"{name}: T24 generated")
    resources = out_dir / "src/main/resources"
    resources.mkdir(parents=True, exist_ok=True)
    # the legacy schema, when a module ships one: Hibernate's generated schema adds foreign keys the
    # legacy database did not have (and JDBC code may insert rows in an order that breaks them)
    schema = next((f for f in sorted(resources.rglob("*.sql"))
                   if re.search(r"\bcreate\s+table\b", f.read_text(encoding="utf-8", errors="replace"), re.I)), None)
    db = (["spring.jpa.hibernate.ddl-auto=none", "spring.sql.init.mode=always",
           f"spring.sql.init.schema-locations=classpath:{schema.relative_to(resources).as_posix()}"]
          if schema else ["spring.jpa.hibernate.ddl-auto=update"])
    if schema:
        log.append(f"database: T24 legacy schema {schema.name} used (no generated schema)")
    props = [f"spring.application.name={meta['domain']}-modern",
             "spring.datasource.url=jdbc:h2:mem:legacy;DB_CLOSE_DELAY=-1", "spring.datasource.username=sa",
             "spring.datasource.password=", *db, "spring.jpa.open-in-view=false",
             "# field injection between EJBs often forms cycles; Java EE containers allowed them",
             "spring.main.allow-circular-references=true"]
    if _uses(compiled_texts, r"@JmsListener|jakarta\.jms\."):
        props.append("spring.artemis.mode=embedded")
    if war:
        props += ["spring.mvc.view.prefix=/", "spring.mvc.view.suffix=.jsp"]
    (resources / "application.properties").write_text("\n".join(props) + "\n", encoding="utf-8")
    group = ".".join(pkg.split(".")[:2])
    (out_dir / "pom.xml").write_text(spring_pom_real(f"{meta['domain']}-modern", group, compiled_texts,
                                                     pm.pom.get("dependencies", []), war), encoding="utf-8")
    log.append(f"pom.xml: T24 one Spring Boot {SPRING_BOOT_VERSION} project, Java 17, starters for the APIs in use")

    # smoke tests: the context starts, and each servlet URL answers without a server error
    urls = sorted({u for c in pm.classes.values() if "WebServlet" in c.annotations and c.name not in dead_cls
                   and c.name not in {m["class"] for m in manual}
                   for u in re.findall(r'"(/[\w/.\-]*)"', _servlet_annotation(pm, c)) if "*" not in u})
    test_dir = out_dir / "src/test/java" / pkg.replace(".", "/")
    test_dir.mkdir(parents=True, exist_ok=True)
    (test_dir / "ApplicationSmokeTest.java").write_text(_smoke_test(pkg, urls), encoding="utf-8")
    log.append(f"tests: T24 smoke tests (context starts; {len(urls)} servlet URLs answer without a 5xx)")
    return {"log": log, "diffs": diffs, "file_map": file_map, "manual": manual, "smoke_urls": urls,
            "model": {"model_used": 0, "fallback": 0, "reasons": {}, "units": 0, "seconds": 0.0},
            "inputs": {}, "fallbacks": {}}


def _servlet_annotation(pm, c) -> str:
    lines = pm.sources.get(c.file, "").splitlines()
    head = "\n".join(lines[max(c.start - 15, 0):c.start + 2])
    m = list(re.finditer(r"@WebServlet\s*\(", head))
    return head[m[-1].start():_span(head, m[-1].end() - 1)] if m else ""


def _smoke_test(pkg: str, urls: list[str]) -> str:
    cases = "".join(f'        "{u}",\n' for u in urls)
    return f"""package {pkg};

import static org.junit.jupiter.api.Assertions.assertTrue;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.test.web.client.TestRestTemplate;

/** Generated for a real project (no ground truth): the application starts and its servlets answer. */
@SpringBootTest(webEnvironment = SpringBootTest.WebEnvironment.RANDOM_PORT)
class ApplicationSmokeTest {{

    @Autowired
    private TestRestTemplate rest;

    @Test
    void contextLoads() {{
    }}
""" + (f"""
    @ParameterizedTest
    @ValueSource(strings = {{
{cases}    }})
    void servletAnswersWithoutServerError(String url) {{
        int status = rest.getForEntity(url, String.class).getStatusCode().value();
        assertTrue(status < 500, url + " answered " + status);
    }}
""" if urls else "") + "}\n"


# ----------------------------------------------------------------------------
# compile, and move what does not compile to manual/
# ----------------------------------------------------------------------------
ERROR_LINE = re.compile(r"\[ERROR\]\s+(.+?\.java):\[(\d+),\d+\]\s*(.*)")   # paths may contain spaces


def _prune_generated(out_dir: Path, gone: set) -> None:
    """Drop classes moved to manual/ from the generated WebSocket and Jersey registrations."""
    for name in ("WebSocketConfig", "JerseyConfig"):
        for f in out_dir.glob(f"src/main/java/**/{name}.java"):
            t = f.read_text(encoding="utf-8")
            for g in gone:
                t = re.sub(rf"\s*register\([\w.]*\b{g}\.class\);", "", t)
                t = re.sub(rf"[\w.]*\b{g}\.class(, )?", "", t).replace(", )", ")")
            f.write_text(t, encoding="utf-8")


def compile_quarantine(out_dir: str | Path, res: dict, mvn: str, rounds: int = 12, timeout: int = 1200) -> dict:
    """Compile; move every class with a compiler error to manual/ (with the error) and compile again,
    until the rest compiles. Returns the status, the rounds and the compile rate over migrated classes."""
    out_dir = Path(out_dir)
    root = out_dir.resolve().as_posix().lower()
    main = [r for r in res["file_map"].values() if not r.startswith("manual/")]
    moved = []
    status, tail = "failed", ""
    for n in range(1, rounds + 1):
        p = subprocess.run([mvn, "-q", "-B", "compile"], cwd=out_dir, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
        if p.returncode == 0:
            status = "compiles"
            break
        text = p.stdout + p.stderr
        tail = text[-1500:]
        errs: dict[str, str] = {}
        for m in ERROR_LINE.finditer(text):
            f = m.group(1).replace("\\", "/")
            if "src/main/java/" not in f:
                continue
            rel = "src/main/java/" + f.split("src/main/java/", 1)[1]
            if (out_dir / rel).exists() and rel.startswith("src/main/java/"):
                errs.setdefault(rel, f"line {m.group(2)}: {m.group(3).strip()}")
        generated = {r for r in errs if r not in main}
        if not errs or generated == set(errs):
            status = "failed: " + ("generated classes do not compile" if errs else "build error (see tail)")
            break
        for rel, why in sorted(errs.items()):
            if rel in generated:
                continue
            dst = out_dir / "manual" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(out_dir / rel), dst)
            moved.append({"class": Path(rel).stem, "file": rel, "reason": why, "stage": f"compile round {n}"})
            for k, v in res["file_map"].items():
                if v == rel:
                    res["file_map"][k] = "manual/" + rel
        _prune_generated(out_dir, {Path(r).stem for r in errs if r not in generated})
    res.setdefault("manual", []).extend(moved)
    total = len(res["file_map"])
    in_build = sum(1 for v in res["file_map"].values() if not v.startswith("manual/"))
    return {"status": status, "rounds": n, "classes": total, "compiled": in_build if status == "compiles" else 0,
            "compile_rate": round(in_build / total, 4) if total and status == "compiles" else 0.0,
            "moved": len(moved), "tail": "" if status == "compiles" else tail}
