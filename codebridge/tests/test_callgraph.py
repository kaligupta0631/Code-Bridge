"""FR-A11: call-graph recall against javap output (recorded text, no JDK needed)."""
import pytest

from codebridge.analysis.analyzers import ablation, build_call_graph, dead_code
from codebridge.analysis.javaparse import ingest
from codebridge.evaluation.callgraph import graph_edges, parse_javap, reference_edges, score

JAVA = {
    "Shop.java": """package a;
@WebServlet("/shop")
public class Shop extends Base {
    private static final Rates RATES = Rates.load();
    static { Audit.start(); }
    protected void doGet(HttpServletRequest q, HttpServletResponse r) {
        Runnable t = new Runnable() { public void run() { helper(); } };
        go(() -> RATES.apply());
        new Line().print();
    }
    private void go(Runnable r) { r.run(); }
    static class Line { void print() { } }
}
""",
    "Base.java": "package a;\npublic class Base extends HttpServlet {\n    void helper() { }\n    void unused() { }\n}\n",
    "Rates.java": "package a;\npublic class Rates {\n    static Rates load() { return new Rates(); }\n    void apply() { }\n}\n",
    "Audit.java": "package a;\npublic class Audit {\n    static void start() { }\n    static void stop() { }\n}\n",
    "Other.java": "package a;\npublic class Other {\n    static class Line { void print() { } }\n}\n"}

JAVAP = """Classfile /x/a/Shop.class
public class a.Shop extends a.Base
  this_class: #1                          // a/Shop
  super_class: #2                         // a/Base
{
  public a.Shop();
    flags: (0x0001) ACC_PUBLIC
         1: invokespecial #1                  // Method a/Base."<init>":()V
  protected void doGet(jakarta.servlet.http.HttpServletRequest, jakarta.servlet.http.HttpServletResponse);
    flags: (0x0004) ACC_PROTECTED
         5: invokespecial #7                  // Method a/Shop$1."<init>":(La/Shop;)V
        12: invokedynamic #9,  0              // InvokeDynamic #0:run:()Ljava/lang/Runnable;
        15: invokevirtual #10                 // Method go:(Ljava/lang/Runnable;)V
        19: invokespecial #11                 // Method a/Shop$Line."<init>":()V
        22: invokevirtual #12                 // Method a/Shop$Line.print:()V
  private void go(java.lang.Runnable);
    flags: (0x0002) ACC_PRIVATE
         1: invokeinterface #13,  1           // InterfaceMethod java/lang/Runnable.run:()V
  private static void lambda$doGet$0();
    flags: (0x100a) ACC_PRIVATE, ACC_STATIC, ACC_SYNTHETIC
         3: invokevirtual #14                 // Method a/Rates.apply:()V
  static {};
    flags: (0x0008) ACC_STATIC
         0: invokestatic  #15                 // Method a/Rates.load:()La/Rates;
         6: invokestatic  #16                 // Method a/Audit.start:()V
}
Classfile /x/a/Shop$1.class
class a.Shop$1 implements java.lang.Runnable
  this_class: #1                          // a/Shop$1
  super_class: #2                         // java/lang/Object
{
  public void run();
    flags: (0x0001) ACC_PUBLIC
         4: invokevirtual #3                  // Method a/Shop.helper:()V
}
EnclosingMethod: #20.#21                // a.Shop.doGet
Classfile /x/a/Shop$Line.class
class a.Shop$Line
  this_class: #1                          // a/Shop$Line
  super_class: #2                         // java/lang/Object
{
  void print();
    flags: (0x0000)
}
Classfile /x/a/Base.class
public class a.Base extends jakarta.servlet.http.HttpServlet
  this_class: #1                          // a/Base
  super_class: #2                         // jakarta/servlet/http/HttpServlet
{
  void helper();
    flags: (0x0000)
}
Classfile /x/a/Rates.class
public class a.Rates
  this_class: #1                          // a/Rates
  super_class: #2                         // java/lang/Object
{
  static a.Rates load();
    flags: (0x0008) ACC_STATIC
         0: new           #7                  // class a/Rates
         4: invokespecial #9                  // Method "<init>":()V
}
Classfile /x/a/Audit.class
public class a.Audit
  this_class: #1                          // a/Audit
  super_class: #2                         // java/lang/Object
{
  static void start();
    flags: (0x0008) ACC_STATIC
}
"""


@pytest.fixture
def pm(tmp_path):
    src = tmp_path / "src/main/java/a"
    src.mkdir(parents=True)
    for name, text in JAVA.items():
        (src / name).write_text(text)
    return ingest(tmp_path)


def test_every_call_of_the_compiler_is_in_the_graph(pm):
    line = "Shop$Line" if "Shop$Line" in pm.classes else "Line"
    ref = reference_edges(parse_javap(JAVAP), pm)
    assert ref == {("Shop.doGet", "Shop.go"), ("Shop.doGet", "Base.helper"), ("Shop.doGet", "Rates.apply"),
                   ("Shop.doGet", f"{line}.<init>"), ("Shop.doGet", f"{line}.print"),
                   ("Shop.<init>", "Rates.load"), ("Shop.<init>", "Audit.start"),
                   ("Rates.load", "Rates.<init>")}
    s = score(ref, graph_edges(pm))
    assert s["recall"] == 1.0 and s["missed"] == [] and 0 < s["precision"] <= 1


def test_static_blocks_and_field_initializers_keep_their_calls_alive(pm):
    dead = {f"{d['class']}.{d['method']}" for d in dead_code(pm, build_call_graph(pm))["dead_methods"]}
    assert {"Audit.stop", "Base.unused"} <= dead and not dead & {"Audit.start", "Rates.load", "Rates.apply"}
    with ablation("jee"):                    # as in M1: only the methods' own calls
        dead = {f"{d['class']}.{d['method']}" for d in dead_code(pm, build_call_graph(pm))["dead_methods"]}
    assert "Audit.start" in dead
