"""Real Java EE projects (FR-T8, M5): the Java EE analysis and the T14-T24 rules, on a small fixture.

No Java, Maven or network: the fixture is two Maven modules written here, and compiling is not tested.
"""
from __future__ import annotations

from pathlib import Path

from codebridge.analysis.analyzers import _property, ablation, build_call_graph, dead_code, jee_entry_points
from codebridge.analysis.javaparse import ingest
from codebridge.analysis.run import analyze
from codebridge.pipeline.graph import Command, build_graph, job_config, pending_interrupt
from codebridge.transform.real_code import (cdi_to_spring, classify, common_package, ejb_to_spring,
                                            lookups_to_spring, mdb_to_listener, resources_to_injection,
                                            schedules_to_spring, to_jakarta, transform_real_project)

PKG = "com.acme.shop"

FILES = {
    "shop-ejb/pom.xml": "<project><artifactId>shop-ejb</artifactId></project>",
    "shop-web/pom.xml": "<project><artifactId>shop-web</artifactId><packaging>war</packaging></project>",
    "shop-ejb/src/main/java/com/acme/shop/ejb/OrderService.java": """package com.acme.shop.ejb;

import javax.ejb.EJBException;
import javax.ejb.Stateless;
import javax.ejb.TransactionAttribute;
import javax.ejb.TransactionAttributeType;

@Stateless
public class OrderService implements OrderRemote {

    @TransactionAttribute(TransactionAttributeType.REQUIRES_NEW)
    public int place(int qty) {
        if (qty <= 0) {
            throw new EJBException("bad quantity");
        }
        return qty * 2;
    }

    public void neverCalled() {
        System.out.println("x");
    }
}
""",
    "shop-ejb/src/main/java/com/acme/shop/ejb/OrderRemote.java": """package com.acme.shop.ejb;

import javax.ejb.Remote;

@Remote
public interface OrderRemote {
    int place(int qty);
}
""",
    "shop-ejb/src/main/java/com/acme/shop/ejb/Pricing.java": """package com.acme.shop.ejb;

public class Pricing {
    public static int unused() {
        return 1;
    }
}
""",
    "shop-web/src/main/java/com/acme/shop/web/OrderServlet.java": """package com.acme.shop.web;

import java.io.IOException;
import javax.ejb.EJB;
import javax.servlet.annotation.WebServlet;
import javax.servlet.http.HttpServlet;
import javax.servlet.http.HttpServletRequest;
import javax.servlet.http.HttpServletResponse;
import com.acme.shop.ejb.OrderService;

@WebServlet(urlPatterns = { "/order" })
public class OrderServlet extends HttpServlet {

    @EJB
    private OrderService orders;

    @Override
    protected void doGet(HttpServletRequest req, HttpServletResponse resp) throws IOException {
        resp.getWriter().print(orders.place(1));
    }
}
""",
    "shop-web/src/main/java/com/acme/shop/web/CartBean.java": """package com.acme.shop.web;

import javax.faces.bean.ManagedBean;
import javax.inject.Named;
import javax.enterprise.context.SessionScoped;

@Named("cart")
@SessionScoped
public class CartBean {
    private int maxItems;
    private int total;

    public int getTotal() {
        return total;
    }

    public void setmaxItems(int maxItems) {
        this.maxItems = maxItems;
    }

    public int getMaxItems() {
        return maxItems;
    }

    public int getUnbound() {
        return 0;
    }
}
""",
    "shop-web/src/main/webapp/cart.xhtml": "<h:outputText value=\"#{cart.total}\"/><h:inputText value=\"#{cart.maxItems}\"/>",
}


def write_fixture(root: Path) -> Path:
    for rel, text in FILES.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8")
    return root


# ---------------------------------------------------------------------------- analysis

def test_multi_module_project_is_read_as_one():
    assert _property("getTSIA") == "TSIA" and _property("getTopGainers") == "topGainers"
    assert _property("setmaxQuotes") == "maxQuotes"          # JavaBeans: still the property maxQuotes


def test_java_ee_entry_points_and_dead_code(tmp_path):
    root = write_fixture(tmp_path / "shop")
    pm = ingest(root)
    assert sorted(pm.modules) == ["shop-ejb", "shop-web"]
    assert {"OrderService", "OrderServlet", "CartBean", "OrderRemote", "Pricing"} <= set(pm.classes)
    assert any(v.endswith("cart.xhtml") for v in pm.views)
    roots, _ = jee_entry_points(pm)
    assert "OrderServlet.doGet" in roots                       # @WebServlet: called by the container
    assert "OrderRemote.place" in roots                        # @Remote: called from outside the application
    dc = dead_code(pm, build_call_graph(pm))
    dead = {f"{d['class']}.{d['method']}" for d in dc["dead_methods"]}
    assert {"OrderService.neverCalled", "CartBean.getUnbound", "Pricing.unused"} <= dead
    # bound in the view (EL), including the setter whose name breaks the camel-case convention
    assert not dead & {"CartBean.getTotal", "CartBean.setmaxItems", "CartBean.getMaxItems", "OrderService.place"}
    # with the Java EE analysis off, the analyzer is the M1 one: the servlet has no known caller
    with ablation("jee"):
        dead_m1 = {f"{d['class']}.{d['method']}" for d in dead_code(pm, build_call_graph(pm))["dead_methods"]}
    assert "OrderServlet.doGet" in dead_m1 and "CartBean.getTotal" in dead_m1


def test_implemented_types_are_read_whole(tmp_path):
    f = tmp_path / "src/main/java/a/Sorter.java"
    f.parent.mkdir(parents=True)
    f.write_text("package a;\n\npublic class Sorter implements java.io.Serializable, java.util.Comparator<Item>, "
                 "Runnable {\n    public void run() {\n    }\n}\n")
    assert ingest(tmp_path).classes["Sorter"].interfaces == ["Serializable", "Comparator", "Runnable"]


def test_classes_are_classified_for_the_plan(tmp_path):
    pm = ingest(write_fixture(tmp_path / "shop"))
    kind = {c.name: classify(c, pm.sources[c.file]) for c in pm.classes.values()}
    assert kind["OrderService"] == "ejb" and kind["OrderServlet"] == "servlet"
    assert kind["CartBean"] == "jsf" and kind["Pricing"] == "helper"
    assert common_package(c.package for c in pm.classes.values()) == PKG


# ---------------------------------------------------------------------------- rules, one at a time

def test_t14_javax_to_jakarta_keeps_jdk_packages():
    log = []
    out = to_jakarta("import javax.servlet.http.HttpServlet;\nimport javax.sql.DataSource;\n"
                     "import javax.annotation.PostConstruct;\n", "A", log)
    assert "jakarta.servlet.http.HttpServlet" in out and "jakarta.annotation.PostConstruct" in out
    assert "javax.sql.DataSource" in out                     # part of the JDK, not of Java EE
    assert log


def test_t15_ejb_becomes_a_transactional_service():
    log = []
    src = to_jakarta(FILES["shop-ejb/src/main/java/com/acme/shop/ejb/OrderService.java"], "OrderService", [])
    out = ejb_to_spring(src, "OrderService", log, PKG)
    assert "@Service" in out and "@Transactional" in out
    assert "@Transactional(propagation = Propagation.REQUIRES_NEW)" in out
    assert "new RuntimeException(\"bad quantity\")" in out
    assert "jakarta.ejb" not in out and "@Stateless" not in out
    assert any("T15" in x for x in log)


def test_t16_cdi_scopes_and_injection():
    log = []
    src = to_jakarta(FILES["shop-web/src/main/java/com/acme/shop/web/CartBean.java"], "CartBean", [])
    src = src.replace("private int total;", "@Inject private Pricing pricing;\n    private int total;")
    out = cdi_to_spring(src, "CartBean", log, "cdi")
    assert '@Component("cart")' in out and "@SessionScope" in out and "@Autowired" in out
    assert "@Named" not in out and "@SessionScoped" not in out and "@Inject" not in out


def test_t18_message_driven_bean_becomes_a_jms_listener():
    src = """package a;

import jakarta.ejb.MessageDriven;
import jakarta.ejb.ActivationConfigProperty;
import jakarta.jms.Message;
import jakarta.jms.MessageListener;

@MessageDriven(activationConfig = {
    @ActivationConfigProperty(propertyName = "destinationLookup", propertyValue = "jms/TradeStreamerTopic"),
    @ActivationConfigProperty(propertyName = "destinationType", propertyValue = "jakarta.jms.Topic") })
public class Streamer implements MessageListener {
    public void onMessage(Message m) {
    }
}
"""
    topics, log = set(), []
    out = mdb_to_listener(src, "Streamer", log, topics)
    assert '@JmsListener(destination = "TradeStreamerTopic", containerFactory = "topicListenerFactory")' in out
    assert "@Component" in out and "@MessageDriven" not in out and "jakarta.ejb" not in out
    assert topics == {"TradeStreamerTopic"}


def test_t20_t21_resources_and_jndi_lookups():
    src = """package com.acme.shop.web;

import jakarta.annotation.Resource;
import jakarta.enterprise.concurrent.ManagedExecutorService;
import jakarta.jms.Queue;
import javax.sql.DataSource;

public class Broker {
    @Resource(lookup = "jms/BrokerQueue")
    private Queue queue;
    @Resource
    private ManagedExecutorService pool;
    private DataSource ds;

    void init() throws Exception {
        ds = (DataSource) new InitialContext().lookup("java:comp/env/jdbc/TradeDataSource");
    }
}
"""
    dest, log = {}, []
    out = resources_to_injection(src, "Broker", log, dest)
    assert '@Autowired @Qualifier("BrokerQueue")' in out and dest == {"BrokerQueue": "Queue"}
    assert "private ExecutorService pool" in out and "import java.util.concurrent.ExecutorService;" in out
    out = lookups_to_spring(out, "Broker", log, PKG)
    assert 'SpringContext.lookup("java:comp/env/jdbc/TradeDataSource", DataSource.class)' in out
    assert f"import {PKG}.SpringContext;" in out


def test_t22_ejb_timer_becomes_a_spring_schedule():
    src = """package a;

import jakarta.ejb.Schedule;

public class Ticker {
    @Schedule(minute = "*/5", hour = "*")
    private void tick() {
    }
}
"""
    out = schedules_to_spring(src, "Ticker", [])
    assert '@Scheduled(cron = "0 */5 * * * *")' in out
    assert "private void tick" not in out                     # reachable through the Spring proxy


# ---------------------------------------------------------------------------- the whole project

def test_real_project_is_merged_into_one_spring_boot_build(tmp_path):
    root = write_fixture(tmp_path / "shop")
    analysis = analyze(root, with_baselines=False)
    meta = {"package": PKG, "domain": "shop", "entities": [], "real": True}
    out = tmp_path / "out"
    res = transform_real_project(root, out, analysis, meta)
    java = out / "src/main/java/com/acme/shop"
    service = (java / "ejb/OrderService.java").read_text()
    assert "@Service" in service and "neverCalled" not in service          # approved dead code removed
    assert not (java / "ejb/Pricing.java").exists()                         # dead class removed
    assert "@EJB" not in (java / "web/OrderServlet.java").read_text()
    assert [m["class"] for m in res["manual"]] == ["CartBean"]              # JSF: no Spring Boot runtime
    assert (out / "manual").rglob("CartBean.java")
    app = (java / "Application.java").read_text()
    assert "@SpringBootApplication" in app and "@ServletComponentScan" in app
    pom = (out / "pom.xml").read_text()
    assert "spring-boot-starter-web" in pom and "<java.version>17</java.version>" in pom
    assert (out / "src/main/webapp/cart.xhtml").exists()
    smoke = next(out.rglob("ApplicationSmokeTest.java")).read_text()
    assert '"/order"' in smoke


def test_pipeline_runs_a_real_project_through_both_gates(tmp_path):
    root = write_fixture(tmp_path / "shop")
    g = build_graph()
    cfg = job_config()
    res = g.invoke({"project_dir": str(root), "staging_dir": str(tmp_path / "stage"), "output_dir": str(tmp_path / "o"),
                    "meta": {}, "run_maven": False, "events": []}, cfg)
    assert pending_interrupt(res)["gate"] == 1
    assert res["meta"]["real"] and res["meta"]["package"] == PKG
    targets = {st["class"]: st["target"] for st in res["plan"]["steps"]}
    assert targets["CartBean"].startswith("manual:") and "@Service" in targets["OrderService"]
    res = g.invoke(Command(resume={"approved": True, "reviewer": "test"}), cfg)
    assert pending_interrupt(res)["gate"] == 2
    assert "real-project rules" in res["transform"]["engine"]
    t = res["tests"]
    assert t["rules_after"] == t["rules_before"] and t["rules_lost"] == []   # EJBException rename is not a loss
    md = res["docs"]["markdown"]
    assert "## Manual work" in md and "`CartBean`" in md and "shop-ejb, shop-web" in md
    res = g.invoke(Command(resume={"approved": True, "reviewer": "test"}), cfg)
    assert res["published"]["zip"].endswith(".zip")
